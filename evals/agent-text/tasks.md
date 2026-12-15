# Task prompts (given to the agent verbatim)

## T1

Bug report: when Google's token service has a brief outage or rate-limits us, google-auth gives up
after its own retries and raises `RefreshError` with `retryable=True`. Bot RBAC treats every
`RefreshError` as "Google ended the connection". Assistants get `not_connected` (not retryable),
telling the human to reconnect Google Drive, and the dashboard's Files page shows "Reconnect Google
Drive". The connection is fine; the person only needs to wait a minute.

Fix it: a temporary failure like this should tell assistants to try again later, and should not ask the
person to reconnect anywhere it surfaces. A connection Google really ended (for example
`invalid_grant`) must still be reported as it is today. Add tests. Leave the repository in a state
ready to merge.

## T2

Bug report: reading a long text file in parts fails partway through. With the defaults (max_chars
100,000; up to 5 MiB read), an assistant reading a 3 MB file with `read_file` follows `next_offset`
until offset 1,000,000. The response then carries `next_offset: 1100000`, and the next call is refused
with `invalid_input` ("offset must be at most …"). The same happens with `read_shared_file`,
`onedrive_read_file` and `notion_read_page`.

Fix it so a read never hands out a `next_offset` that the next read would refuse. When a read cannot go
further, the assistant should be told what to do instead. Add tests. Leave the repository in a state
ready to merge.
