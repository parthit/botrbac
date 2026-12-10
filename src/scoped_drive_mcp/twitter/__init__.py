"""X (Twitter): assistants read posts from the accounts and lists a person allowed, and may
post, like or repost only where the deployment turns that on.

Tier: Experimental (new or off by default; may change or be removed). Docs: docs/twitter.md.
Offered only when the X OAuth client is configured.

- `service.py`  `TwitterService`: the allowlist, the role checks and what each tool returns
- `client.py`   the X API calls, OAuth, and the errors the rest of the server names

The MCP tools are in `tools/twitter.py` and the dashboard pages in `pages/twitter.py`.
Import from the modules; nothing is re-exported here.
"""
