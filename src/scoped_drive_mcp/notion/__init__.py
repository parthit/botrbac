"""Notion: assistants read the pages and databases a person allowed, and may add a page
under one only where the deployment turns that on.

Tier: Beta (works and is tested, but newer; details may change). Docs: docs/notion.md.
Offered only when the Notion OAuth client is configured.

- `service.py`  `NotionService`: the allowlist, the access walk and what each tool returns
- `client.py`   the Notion API calls, OAuth, and the errors the rest of the server names

The MCP tools are in `tools/notion.py`; the dashboard pages are in `pages/connections.py`.
Import from the modules; nothing is re-exported here.
"""
