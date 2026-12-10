"""OneDrive: assistants read, and if their role may edit, change, the files and folders a
person allowed.

Tier: Beta (works and is tested, but newer; details may change). Docs: docs/onedrive.md.
Offered only when the Microsoft OAuth client is configured.

- `service.py`  `OneDriveService`: the allowlist, the access walk and what each tool returns
- `client.py`   the Microsoft Graph calls, OAuth, and the errors the rest of the server names

The MCP tools are in `tools/onedrive.py`; the dashboard pages are in `pages/connections.py`.
Import from the modules; nothing is re-exported here.
"""
