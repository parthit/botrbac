An X Article longer than `MAX_CHARS` can only be read up to the cap today, and there is no way to get the rest. Let assistants read it in parts: `twitter_read_post` takes an `offset` and answers with a `next_offset`, the way `read_file` does, so an assistant calls it again until there is no `next_offset` and then has the whole text.

When `twitter_read_timeline` or `twitter_search` returns a post that was cut short, its own entry in `posts` should say so: `"truncated": true` and the `next_offset` to continue from with `twitter_read_post`.
