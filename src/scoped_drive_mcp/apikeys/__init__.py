"""Keys: a person saves an API key and the base URL it is for; their assistants call that
API through Bot RBAC and never hold the key.

Tier: Experimental (new or off by default; may change or be removed). Docs: docs/keys.md.
Offered only when the deployment sets KEYS_ENABLED and has an ENCRYPTION_KEY.

- `service.py`  `KeysService`: the saved keys, their limits, the endpoints an assistant
                found or asked for, and what each tool returns
- `shape.py`    reading a base URL, a method and a path template; the shape of a call
- `http.py`     the one outbound HTTPS request, pinned to a public address

The MCP tools are in `tools/keys.py` and the dashboard pages in `pages/keys.py`.
Import from the modules; nothing is re-exported here.
"""
