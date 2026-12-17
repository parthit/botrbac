"""Chunked upload tools, for a file too big to pass inline to upload_file (or, when
OneDrive is set up, onedrive_upload_file). One set of append_chunk, finish_upload and
cancel_upload serves both: the session remembers where the file goes."""

import mimetypes
from collections.abc import Callable
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import Field

from ..auth import current_principal
from ..bridge import MailboxError
from ..bridge.attachments import MAX_ATTACHMENT_BYTES, TYPES, clean_filename, normalize_mime
from ..onedrive.service import OneDriveService
from ..policy import (
    ATTACHMENT_SEND,
    PayloadToolError,
    PermissionDeniedError,
    check_permission,
    has_permission,
    require,
)
from ..service import DriveService
from ..uploads import DEFAULT_CHUNK, UploadError, UploadSessions
from .common import WRITE, Guarded, _run
from .shared import RunShared

# Parameter descriptions shown in each tool's input schema.
P_NAME = Field(description=("The file's name, with its extension."))
P_MIME_TYPE = Field(description=("The file's media type, e.g. application/pdf."))
P_SIZE = Field(description=("The whole file's exact size in bytes."))
P_SHA256 = Field(description=("The whole file's SHA-256, as 64 hex characters."))
P_PARENT_ID = Field(
    description=(
        "Id of the folder to create the file in. May be omitted only when "
        "exactly one folder is allowed."
    )
)
P_CHUNK_SIZE = Field(description=("Bytes in each piece but the last (1024 to 524288)."))
P_OWNER = Field(
    description=(
        "Email of the paired person whose shared, editable folder this goes "
        "into. Omit for your human's own files."
    )
)
P_DIRECT = Field(
    description=(
        "True if you can run a command that reaches the internet (curl): the "
        "answer then has upload_command."
    )
)
P_FOR_MESSAGE = Field(
    description=(
        "True to attach the file to a mailbox message instead of writing it to Drive: no "
        "parent_id, up to 10 MB, and after finish_upload pass the upload_id in "
        "send_message or reply attachments. Needs attachments:send."
    )
)
P_UPLOAD_ID = Field(description=("The upload_id that start_upload returned."))
P_INDEX = Field(description=("Which piece this is, counting from 0."))
P_CONTENT_BASE64 = Field(description=("This piece's bytes, base64-encoded."))


def _shared_write_allowed() -> None:
    """An upload into another person's folder is `upload_shared_file` by another route, so
    it needs what that tool needs: the level, and the app's "Shared with me" switch."""
    try:
        check_permission(current_principal.get(), "upload_shared_file")
    except PermissionDeniedError as exc:
        raise ToolError(f"Permission denied: {exc}") from None


def register(
    mcp: FastMCP,
    guarded: Guarded,
    service: DriveService,
    sessions: UploadSessions,
    run_shared: RunShared,
    onedrive: OneDriveService | None = None,
) -> None:
    # ---- chunked uploads (uploads.py) ----------------------------------------------

    def upload_who() -> dict[str, str | None]:
        principal = current_principal.get()
        return {
            "email": principal.email if principal else None,
            "token_name": principal.token_name if principal else None,
            "grant_id": principal.grant_id if principal else None,
        }

    def run_upload[T](fn: Callable[[], T]) -> T:
        try:
            return fn()
        except UploadError as exc:
            raise PayloadToolError(exc.payload()) from None

    def next_step(started: dict[str, Any]) -> str:
        if "upload_command" in started:
            return (
                "Run upload_command with FILE replaced by the file's path (it PUTs the "
                "whole file to upload_url), then call finish_upload. If your sandbox can't "
                "reach that host, send the pieces with append_chunk instead."
            )
        return (
            "Send each chunk with append_chunk (index 0 to chunk_count - 1), then call "
            "finish_upload."
        )

    def begin_upload(
        name: str,
        mime_type: str,
        size: int,
        sha256: str,
        parent_id: str | None,
        chunk_size: int,
        owner: str | None,
        direct: bool,
        for_message: bool = False,
    ) -> dict[str, Any]:
        if for_message:
            return begin_attachment_upload(name, mime_type, size, sha256, chunk_size, direct)
        name, mime_type = service.check_upload_meta(name, mime_type)
        who = upload_who()
        if owner:
            # Writing into another person's folder is upload_shared_file by another
            # route: the same level and the same "Shared with me" switch apply.
            _shared_write_allowed()
            checked = run_shared("check_upload_parent", owner, parent_id)
            parent = checked["parent_id"]
            owner = checked["owner"]
        else:
            parent = service.resolve_parent(parent_id)
        started = run_upload(
            lambda: sessions.start(
                who,
                name=name,
                mime_type=mime_type,
                parent_id=parent,
                size=size,
                sha256=sha256,
                chunk_size=chunk_size,
                owner=owner or None,
                direct=direct,
            )
        )
        return {
            **started,
            "parent_id": parent,
            **({"owner": owner} if owner else {}),
            "next": next_step(started),
        }

    def begin_attachment_upload(
        name: str, mime_type: str, size: int, sha256: str, chunk_size: int, direct: bool
    ) -> dict[str, Any]:
        """A file for a mailbox message: the attachment checks on its name and type now,
        and on its content when the message is sent."""
        if not has_permission(current_principal.get(), ATTACHMENT_SEND):
            raise PayloadToolError(
                {
                    "error": "attachments_not_allowed",
                    "message": "This connection may not send attachments. Its owner can "
                    "allow it in Connections (Send attachments).",
                }
            )
        mime = normalize_mime(mime_type)
        if mime not in TYPES:
            raise PayloadToolError(
                {
                    "error": "attachment_type_unsupported",
                    "message": "That mime_type cannot be attached. Supported: "
                    + ", ".join(sorted(TYPES))
                    + ".",
                }
            )
        try:
            clean = clean_filename(name, mime)
        except MailboxError as exc:
            raise PayloadToolError(exc.payload()) from None
        started = run_upload(
            lambda: sessions.start(
                upload_who(),
                name=clean,
                mime_type=mime,
                parent_id="",
                size=size,
                sha256=sha256,
                chunk_size=chunk_size,
                target="attachment",
                direct=direct,
                # Never above the operator's MAX_BYTES either (red team 2026-12-17).
                max_bytes=min(MAX_ATTACHMENT_BYTES, sessions.max_bytes),
            )
        )
        return {
            **started,
            "for_message": True,
            "next": next_step(started)
            + " finish_upload checks the file; then pass this upload_id in the attachments "
            "of send_message or reply.",
        }

    def begin_onedrive_upload(
        onedrive_service: OneDriveService,
        name: str,
        size: int,
        sha256: str,
        parent_id: str | None,
        chunk_size: int,
        direct: bool,
    ) -> dict[str, Any]:
        # The same checks as onedrive_upload_file, before any piece is sent.
        clean, parent = onedrive_service.check_upload(name, parent_id)
        mime_type = mimetypes.guess_type(clean)[0] or "application/octet-stream"
        started = run_upload(
            lambda: sessions.start(
                upload_who(),
                name=clean,
                mime_type=mime_type,
                parent_id=parent,
                size=size,
                sha256=sha256,
                chunk_size=chunk_size,
                target="onedrive",
                direct=direct,
            )
        )
        return {
            **started,
            "parent_id": parent,
            "next": next_step(started),
        }

    def write_onedrive(meta: dict[str, Any], data: bytes) -> dict[str, Any]:
        # The same level (and named-role) check as onedrive_start_upload, at the finish too.
        try:
            check_permission(current_principal.get(), "onedrive_start_upload")
        except PermissionDeniedError as exc:
            raise ToolError(f"Permission denied: {exc}") from None
        if onedrive is None:
            # OneDrive was turned off on the server after this upload started.
            raise PayloadToolError(
                {
                    "error": "onedrive_unavailable",
                    "message": "OneDrive is not set up on this server any more. "
                    "Call cancel_upload.",
                }
            )
        # upload_bytes checks the connection, that it was granted editing, and the folder
        # again: the allowed list may have changed since the upload started.
        return onedrive.upload_bytes(meta["name"], data, meta["parent_id"])

    def complete_upload(upload_id: str) -> dict[str, Any]:
        meta, data = run_upload(lambda: sessions.take(upload_who(), upload_id))
        if meta.get("target") == "attachment":
            # Nothing is written: the file waits for the message that carries it.
            sessions.release(upload_id)
            return {
                "upload_id": upload_id,
                "for_message": True,
                "ready": True,
                "byte_count": len(data),
                "sha256": meta["sha256"],
                "next": "Pass this upload_id in the attachments of send_message or reply "
                "before the upload expires.",
            }
        try:
            if meta.get("target") == "onedrive":
                created = write_onedrive(meta, data)
            elif meta.get("owner"):
                _shared_write_allowed()
                created = run_shared(
                    "upload_bytes",
                    meta["owner"],
                    meta["name"],
                    meta["mime_type"],
                    data,
                    meta["parent_id"],
                    sessions.max_bytes,
                )
            else:
                created = service.upload_bytes(
                    meta["name"],
                    meta["mime_type"],
                    data,
                    meta["parent_id"],
                    max_bytes=sessions.max_bytes,
                )
        except BaseException:
            # Nothing was written, so the pieces stay and finish can be tried again.
            sessions.release(upload_id)
            raise
        sessions.discard(upload_id, meta)
        return {
            **created,
            "upload_id": upload_id,
            "byte_count": len(data),
            "sha256": meta["sha256"],
        }

    @mcp.tool(annotations=WRITE)
    @guarded("start_upload")
    async def start_upload(
        name: Annotated[str, P_NAME],
        mime_type: Annotated[str, P_MIME_TYPE],
        size: Annotated[int, P_SIZE],
        sha256: Annotated[str, P_SHA256],
        parent_id: Annotated[str | None, P_PARENT_ID] = None,
        chunk_size: Annotated[int, P_CHUNK_SIZE] = DEFAULT_CHUNK,
        owner: Annotated[str | None, P_OWNER] = None,
        direct: Annotated[bool, P_DIRECT] = False,
        for_message: Annotated[bool, P_FOR_MESSAGE] = False,
    ) -> dict[str, Any]:
        """Start uploading a file too big to pass inline to upload_file (a PDF, DOCX or
        image you made). Give its exact size in bytes and its SHA-256 (64 hex chars), e.g.
        from `sha256sum`. Then send the bytes in order-independent pieces with append_chunk:
        piece i is bytes [i*chunk_size, (i+1)*chunk_size) of the file, base64-encoded
        (e.g. `split -b 6144 -d`). Every piece but the last is exactly chunk_size bytes
        (default 6144, i.e. 8192 base64 chars; 1024 to 524288). Then call finish_upload,
        which writes the file only if the size and hash match. Same folder checks as
        upload_file. To write into a folder another person shares with you and lets you
        edit, pass their email as owner. The upload expires after 15 minutes. For
        OneDrive, use onedrive_start_upload instead.

        If you can run commands that reach the internet (curl), pass direct=true: the
        answer then has upload_command, which uploads the whole file in one request, so
        you don't copy its bytes into append_chunk calls. Then call finish_upload. On
        direct_unavailable, start again without direct.

        With for_message=true the file is for a mailbox message, not Drive: after
        finish_upload, pass the upload_id in send_message or reply attachments."""
        return await _run(
            begin_upload,
            name,
            mime_type,
            size,
            sha256,
            parent_id,
            chunk_size,
            owner,
            direct,
            for_message,
        )

    @mcp.tool(annotations=WRITE)
    @guarded("append_chunk")
    async def append_chunk(
        upload_id: Annotated[str, P_UPLOAD_ID],
        index: Annotated[int, P_INDEX],
        content_base64: Annotated[str, P_CONTENT_BASE64],
    ) -> dict[str, Any]:
        """Send piece `index` (0-based) of an upload started with start_upload (or
        onedrive_start_upload), as base64.
        Sending the same piece again is harmless; a different piece under the same index is
        refused."""
        return await _run(
            run_upload, lambda: sessions.append(upload_who(), upload_id, index, content_base64)
        )

    @mcp.tool(annotations=WRITE)
    @guarded("finish_upload")
    async def finish_upload(upload_id: Annotated[str, P_UPLOAD_ID]) -> dict[str, Any]:
        """Check the uploaded file (sent through upload_command, or as pieces) against the
        declared size and SHA-256 and create the file in Drive (or in OneDrive, for an
        upload started with onedrive_start_upload).
        Missing pieces are listed in the error (send them and call again). On a mismatch
        nothing is written and the upload is discarded."""
        return await _run(complete_upload, upload_id)

    @mcp.tool(annotations=WRITE)
    @guarded("cancel_upload")
    async def cancel_upload(upload_id: Annotated[str, P_UPLOAD_ID]) -> dict[str, Any]:
        """Discard an unfinished upload and the pieces sent so far. Nothing is written."""
        return await _run(run_upload, lambda: sessions.cancel(upload_who(), upload_id))

    if onedrive is not None:
        onedrive_service = onedrive

        @mcp.tool(annotations=WRITE)
        @require("onedrive_start_upload")
        async def onedrive_start_upload(
            name: Annotated[str, P_NAME],
            size: Annotated[int, P_SIZE],
            sha256: Annotated[str, P_SHA256],
            parent_id: Annotated[str | None, P_PARENT_ID] = None,
            chunk_size: Annotated[int, P_CHUNK_SIZE] = DEFAULT_CHUNK,
            direct: Annotated[bool, P_DIRECT] = False,
        ) -> dict[str, Any]:
            """Start uploading a new OneDrive file too big to pass inline to
            onedrive_upload_file (a PDF, DOCX or image you made). Works like start_upload:
            give the exact size in bytes and the SHA-256 (64 hex chars), send the pieces
            with append_chunk, then call finish_upload, which creates the file in the
            allowed OneDrive folder only if the size and hash match. The type comes from
            the name's extension. A taken name fails with name_taken; nothing is
            overwritten. Omit parent_id only when exactly one OneDrive folder is allowed.
            The upload expires after 15 minutes. With direct=true (you can run curl), the
            answer has upload_command, which uploads the whole file in one request
            instead of append_chunk calls."""
            return await _run(
                begin_onedrive_upload,
                onedrive_service,
                name,
                size,
                sha256,
                parent_id,
                chunk_size,
                direct,
            )
