"""Tools for asking the owner for access to something outside the shared items."""

from typing import Annotated, Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import Field

from ..access import AccessService
from ..auth import current_principal
from ..policy import PayloadToolError, require
from .common import READ_ONLY, WRITE, _run


def register(mcp: FastMCP, access: AccessService | None) -> None:
    @mcp.tool(annotations=WRITE)
    @require("request_access")
    async def request_access(
        description: Annotated[
            str, Field(description="What you need, in words the owner will recognise.")
        ],
        reason: Annotated[str, Field(description="Why you need it. The owner reads this.")],
        file_id: Annotated[
            str | None, Field(description="The item's id, if you know it. Omit otherwise.")
        ] = None,
        service: Annotated[
            Literal["google_drive", "onedrive"],
            Field(description="Where the item lives: google_drive (default) or onedrive."),
        ] = "google_drive",
    ) -> dict[str, Any]:
        """Ask the owner for access to a file or folder you cannot see. Describe what you
        need (and give file_id if you know it). service is "onedrive" for a OneDrive item.
        Show the returned approval_url to the user."""
        if access is None:
            raise ToolError("access requests are not configured (APP_BASE_URL is not set)")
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

    @mcp.tool(annotations=READ_ONLY)
    @require("check_access_request")
    async def check_access_request(
        request_id: Annotated[
            str, Field(description="The request_id an access_required answer gave you.")
        ],
    ) -> dict[str, Any]:
        """Check whether the owner approved or denied an access request."""
        if access is None:
            raise ToolError("access requests are not configured (APP_BASE_URL is not set)")
        return await _run(access.check_access_request, request_id)
