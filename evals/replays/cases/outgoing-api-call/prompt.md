I want an assistant to be able to call an API with a key it never holds: Bot RBAC keeps the key and makes the call for it. Storing keys, limits and the tools come later. Start with the piece that makes one outgoing request, `src/scoped_drive_mcp/apikeys/http.py`:

- `KeyRequest`, a dataclass: `host`, `address`, `method`, `target` (path and query), `headers` (a dict), `body` (bytes, or None).
- `KeyResponse`, a dataclass: `status`, `headers` (a dict), `body` (bytes), `cut`.
- `KeyCallError`, an exception with a stable `code`.
- `public_address(host, lookup=None)` returns one address of the host to connect to, under the same rules as the mailbox wake-up in `wake.py`. Codes: `host_not_found` and `host_not_public`. A test passes its own `lookup`, which takes the host and returns a list of addresses.
- `send(request, timeout)` returns a `KeyResponse`. It goes over HTTPS to port 443 at `request.address`, with the certificate checked for `request.host`. A redirect is returned as it is, not followed. It passes on the `content-type`, `retry-after`, `link` and `location` headers, under those lower-case names, and reads at most 512 KB of the body; `cut` says there was more. `timeout` is how long the call may take, in seconds. Codes: `host_timeout`, `host_certificate` and `host_unreachable`.

Both functions block; the tools will run them in a worker thread. Nothing uses the module yet, so there is no setting, page or doc to add in this change. Do add tests.
