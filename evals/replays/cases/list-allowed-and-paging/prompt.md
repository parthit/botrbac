An assistant connected here has no quick way to see what it can reach, and when a result is cut short it can't get the rest. Three additions:

**`list_allowed()`**, a read-only tool for every role that an assistant can call first. It returns `role`, `services` and `limits` (`max_chars` and `max_bytes`). `services` has an entry for each service the server offers (`google_drive`, `onedrive`, `notion`): `connected` says whether this person has connected it, `roots` is its first 25 allowed items as its own list tool shows them, and `more` says whether there are others.

**Paging in `list_folder` and `search_files`.** Both take an optional `page_token`. When there is more, the result has `truncated: true` and a `next_page_token` to pass back with the same arguments.

**Long files in `read_file`.** It takes an optional `offset` and `max_chars` (which can only lower the server's limit). When there is more text to read, the result has `truncated: true` and a `next_offset`.

Every page and every part goes through the same Allowed list and role checks as a first call. Nothing existing is renamed or removed. OneDrive, Notion and shared files can get paging later.
