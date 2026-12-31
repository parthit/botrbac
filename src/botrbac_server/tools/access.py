"""Tools for asking the person for access to something outside the shared items."""

from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from ..access import AccessService
from ..auth import current_principal
from ..policy import CodedToolError, PayloadToolError, require
from .common import READ_ONLY, WRITE, _run


def _not_configured() -> CodedToolError:
    return CodedToolError(
        "not_configured", "Access requests are not set up on this server (APP_BASE_URL is not set)."
    )


def register(mcp: MCPServer, access: AccessService | None) -> None:
    @mcp.tool(title="Access: ask for an item", annotations=WRITE)
    @require("request_access")
    async def request_access(
        description: Annotated[
            str, Field(description="What you need, in words your human will recognise.")
        ],
        reason: Annotated[str, Field(description="Why you need it.")],
        file_id: Annotated[str | None, Field(description="The item's id, if you know it.")] = None,
        service: Annotated[
            Literal["google_drive", "onedrive"],
            Field(description="Where the item is."),
        ] = "google_drive",
    ) -> dict[str, Any]:
        """Ask your human for a file or folder you cannot see. Show them the returned
        approval_url."""
        if access is None:
            raise _not_configured()
        principal = current_principal.get()
        result = await _run(
            access.request_access,
            description,
            reason,
            file_id,
            token_name=principal.token_name if principal else None,
            service=service,
        )
        if result.get("error") == "access_denied":
            # The owner said no: an error, like the same answer on any other tool.
            raise PayloadToolError(result)
        return result

    @mcp.tool(title="Access: check a request", annotations=READ_ONLY)
    @require("check_access_request")
    async def check_access_request(
        request_id: Annotated[
            str, Field(description="The request_id an access_required answer gave you.")
        ],
    ) -> dict[str, Any]:
        """Check whether your human approved or denied an access request."""
        if access is None:
            raise _not_configured()
        return await _run(access.check_access_request, request_id)
