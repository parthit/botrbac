"""Gmail: assistants read the messages a person put under the labels they allowed. Read-only.

Tier: Experimental (new or off by default; may change or be removed). Docs: docs/gmail.md.
Offered to everyone who signs in, once the Gmail OAuth client is configured.

- `service.py`  `GmailService`: the label allowlist, the checks and what each tool returns
- `client.py`   the Gmail API calls, OAuth, reading a message's parts, and the errors

The MCP tools are in `tools/gmail.py` and the dashboard pages in `pages/gmail.py`.
Import from the modules; nothing is re-exported here.
"""
