"""The download link get_attachment hands out (bridge/attachments.py `download_url`).

The link is a random token, kept in the store for one attachment and one reader, and works
for DOWNLOAD_URL_TTL seconds; the reader must still be able to see the message when it
is used. The file is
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

_TOKEN = re.compile(r"^[A-Za-z0-9_-]{32}$")
_ASCII_NAME = re.compile(r"[^A-Za-z0-9._ -]")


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


def attachment_download_route(mailbox: Mailbox) -> Route:
    async def download(request: Request) -> Response:
        token = str(request.path_params.get("token") or "")
        if not _TOKEN.fullmatch(token):
            return PlainTextResponse("Not found.", status_code=404, headers=SAFE_HEADERS)
        try:
            _reader, _message, shown, data = await anyio.to_thread.run_sync(
                mailbox.open_download, token
            )
        except MailboxError as exc:
            status = 410 if exc.code == "link_expired" else 404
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
