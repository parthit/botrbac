"""Tools for the Vault (item_vault.py): what the person stored for their assistants.

Two steps on purpose. vault_list says what is there, by name and description, and never
holds a value. vault_read hands out one value, needs a reason, and is logged every time.
Registered only where the Vault is offered (ENCRYPTION_KEY is set), and listed only for
an app whose owner turned its Vault switch on (policy.FEATURE_TOOLS "vault").
"""

from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from pydantic import Field

from ..audit import app_tag
from ..auth import current_principal
from ..item_vault import Caller, ItemVault, VaultError
from ..policy import PayloadToolError, require
from .common import READ_ONLY, WRITE, _run

P_ITEM_ID = Field(description="The item's id, from vault_list.")
P_REASON = Field(
    description="Why you need this value, in a few words (at most 200 characters). Your "
    "human sees it in the Vault's log."
)


def register(mcp: FastMCP, vault: ItemVault | None) -> None:
    if vault is None:
        return

    def caller() -> Caller:
        principal = current_principal.get()
        if principal is None:
            return Caller("unknown")
        name = principal.client_name or principal.token_name
        return Caller(name, app_tag(principal.grant_id) if principal.grant_id else None)

    def run(item_id: str | None = None, reason: str = "") -> dict[str, Any]:
        try:
            if item_id is not None:
                return vault.read_for_assistant(item_id, reason, caller())
            return vault.list_for_assistant()
        except VaultError as exc:
            raise PayloadToolError(exc.payload()) from None

    @mcp.tool(annotations=READ_ONLY)
    @require("vault_list")
    async def vault_list() -> dict[str, Any]:
        """List the items your human stored in their Vault for assistants (API keys,
        passwords, small files): each one's id, name, description, kind and size. Values
        are never listed. To use one, call vault_read with its id."""
        return await _run(run)

    @mcp.tool(annotations=WRITE)
    @require("vault_read")
    async def vault_read(
        item_id: Annotated[str, P_ITEM_ID],
        reason: Annotated[str, P_REASON],
    ) -> dict[str, Any]:
        """Get the value of one Vault item: text as value, a file as content_base64. Every
        call is logged for your human with your reason, and an item may allow only a
        number of reads. Ask only for what the task in front of you needs. Do not repeat
        the value in your answer, or put it in a file, message or web request, unless
        your human asked for exactly that."""
        return await _run(run, item_id, reason)
