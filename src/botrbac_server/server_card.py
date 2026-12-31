"""What a directory or crawler may read about this server without signing in.

Two public, read-only documents from the MCP Server Card extension (SEP-2127):

- `GET /mcp/server-card`: the Server Card. Who this server is and where to connect.
- `GET /.well-known/ai-catalog.json`: the AI Catalog, which tells a crawler that knows
  only the domain where the card is.

Neither lists tools: the extension leaves them out on purpose, because what a caller may
use is only known after sign-in. Nothing here depends on who is asking, and nothing here
is a secret; the fields repeat `server.json` (the MCP Registry entry), which a test keeps
in step.
"""

import hashlib
import json
from typing import Any
from urllib.parse import urlsplit

from mcp.types.version import HANDSHAKE_PROTOCOL_VERSIONS, MODERN_PROTOCOL_VERSIONS
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from botrbac_cli import __version__

CARD_PATH = "/mcp/server-card"
CATALOG_PATH = "/.well-known/ai-catalog.json"
CARD_TYPE = "application/mcp-server-card+json"
CATALOG_TYPE = "application/ai-catalog+json"
CARD_SCHEMA = "https://static.modelcontextprotocol.io/schemas/v1/server-card.schema.json"

# The same words as server.json. The card's schema allows a description of at most 100 characters.
NAME = "io.github.parthit/botrbac"
TITLE = "Bot RBAC"
DESCRIPTION = (
    "Access control for AI assistants: only the Google Drive, Notion and OneDrive items you allow."
)
REPOSITORY = {
    "url": "https://github.com/parthit/botrbac",
    "source": "github",
    "id": "1443587519",
}

# The extension's own list (its discovery page, "CORS Requirements" and "Caching").
_HEADERS = {
    "cache-control": "public, max-age=3600",
    "access-control-allow-origin": "*",
    "access-control-allow-methods": "GET",
    "access-control-allow-headers": "Content-Type, If-None-Match",
    "access-control-expose-headers": "ETag",
    "x-content-type-options": "nosniff",
}


def server_card(base_url: str) -> dict[str, Any]:
    """The Server Card for the copy that answers at `base_url`."""
    base = base_url.rstrip("/")
    return {
        "$schema": CARD_SCHEMA,
        "name": NAME,
        "version": __version__,
        "description": DESCRIPTION,
        "title": TITLE,
        "websiteUrl": base,
        "repository": dict(REPOSITORY),
        "icons": [
            {"src": f"{base}/icons/icon-512.png", "mimeType": "image/png", "sizes": ["512x512"]}
        ],
        "remotes": [
            {
                "type": "streamable-http",
                "url": f"{base}/mcp",
                "supportedProtocolVersions": [
                    *HANDSHAKE_PROTOCOL_VERSIONS,
                    *MODERN_PROTOCOL_VERSIONS,
                ],
            }
        ],
    }


def ai_catalog(base_url: str) -> dict[str, Any]:
    """The AI Catalog: one entry, pointing at the card."""
    base = base_url.rstrip("/")
    host = urlsplit(base).hostname or "localhost"
    return {
        "specVersion": "1.0",
        "entries": [
            {
                "identifier": f"urn:air:{host}:mcp:botrbac",
                "type": CARD_TYPE,
                "url": f"{base}{CARD_PATH}",
            }
        ],
    }


def _document(path: str, body: dict[str, Any], media_type: str) -> Route:
    """A fixed JSON document: cacheable, readable from any origin, with an entity tag."""
    content = json.dumps(body, indent=2).encode() + b"\n"
    etag = f'"{hashlib.sha256(content).hexdigest()[:32]}"'
    headers = {**_HEADERS, "etag": etag}

    async def endpoint(request: Request) -> Response:
        if request.method == "OPTIONS":
            return Response(status_code=204, headers=_HEADERS)
        seen = request.headers.get("if-none-match", "")
        if etag in (tag.strip().removeprefix("W/") for tag in seen.split(",")):
            return Response(status_code=304, headers=headers)
        return Response(content, media_type=media_type, headers=headers)

    return Route(path, endpoint, methods=["GET", "OPTIONS"])


def server_card_routes(base_url: str) -> list[Route]:
    """The two routes. They sit outside sign-in, like the OAuth discovery documents."""
    return [
        _document(CARD_PATH, server_card(base_url), CARD_TYPE),
        _document(CATALOG_PATH, ai_catalog(base_url), CATALOG_TYPE),
    ]
