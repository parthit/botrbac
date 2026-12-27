"""The download link get_attachment hands out (bridge/attachments.py `download_url`).

The link is a random token, kept in the store for one attachment and one reader, and works
for DOWNLOAD_URL_TTL seconds. When it is used, the reader must still be able to see the
message and still hold the right to open the file (its app's switches, or its named role,
as they are then); otherwise it gets 403. Requests are limited per address, since the
link, not a sign-in, is what lets one in. The file is
untrusted data from another assistant, so it is only ever a download: a fixed
`application/octet-stream` type whatever it says it is, `nosniff`, an attachment
disposition, and a CSP that sandboxes the response and loads nothing, so an HTML or SVG
file opened from it cannot run a script on this origin.
"""

import re
from urllib.parse import quote

import anyio.to_thread
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route

from .bridge import Mailbox, MailboxError
from .bridge.attachments import DOWNLOAD_PATH
from .ratelimit import allow, ip_identity

_TOKEN = re.compile(r"^[A-Za-z0-9_-]{32}\Z")
_ASCII_NAME = re.compile(r"[^A-Za-z0-9._ -]")
# Downloads per address in a window: plenty for an assistant fetching a message's files,
# and a ceiling on whole-file reads through links (each up to 10 MB).
DOWNLOADS_PER_WINDOW = 60
DOWNLOAD_WINDOW_SECONDS = 300


def content_disposition(filename: str) -> str:
    """`attachment`, with an ASCII fallback name and the real one in RFC 5987 form."""
    fallback = _ASCII_NAME.sub("_", filename)[:120] or "attachment"
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename, safe='')}"


SAFE_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; sandbox",
    "Cache-Control": "no-store",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Referrer-Policy": "no-referrer",
}


_STATUS = {"link_expired": 410, "attachment_blocked": 403}


def attachment_download_route(mailbox: Mailbox) -> Route:
    async def download(request: Request) -> Response:
        token = str(request.path_params.get("token") or "")
        if not _TOKEN.fullmatch(token):
            return PlainTextResponse("Not found.", status_code=404, headers=SAFE_HEADERS)
        ident = ip_identity(request.scope)
        allowed = await anyio.to_thread.run_sync(
            lambda: allow(
                mailbox.store,
                "attachment-download",
                ident,
                DOWNLOADS_PER_WINDOW,
                DOWNLOAD_WINDOW_SECONDS,
            )
        )
        if not allowed:
            return PlainTextResponse(
                "Too many downloads. Try again in a few minutes.",
                status_code=429,
                headers={**SAFE_HEADERS, "Retry-After": str(DOWNLOAD_WINDOW_SECONDS)},
            )
        try:
            _reader, _message, shown, data = await anyio.to_thread.run_sync(
                mailbox.open_download, token
            )
        except MailboxError as exc:
            status = _STATUS.get(exc.code, 404)
            return PlainTextResponse(exc.message, status_code=status, headers=SAFE_HEADERS)
        return Response(
            data,
            media_type="application/octet-stream",
            headers={
                **SAFE_HEADERS,
                "Content-Disposition": content_disposition(str(shown["filename"])),
            },
        )

    return Route(DOWNLOAD_PATH + "{token}", download, methods=["GET"])
