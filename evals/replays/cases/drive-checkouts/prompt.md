Two of my assistants that can both edit the same Drive folder keep overwriting each other. A note on the board works as a claim, but nothing enforces it. Add checkouts: one assistant holds a Google Drive file or folder while it works there, and my other connected apps can't write to it until it lets go.

Three MCP tools:

- `checkout(file_id, ttl_seconds?, note?)` holds a file or folder for the app that calls it. A held folder covers everything in it. A hold lasts an hour by default, 60 seconds to 24 hours, and checking out again renews it.
- `checkin(file_id)` lets go early. Only the app that holds it can.
- `list_checkouts()` returns `checkouts`, a list with each item's `file_id`, who holds it, the note and when it runs out.

While one app holds something, the others get the error code `checked_out` from every tool that writes to my Drive there (`update_file_content`, `rename_file`, `trash_file`, `create_doc`, `create_folder`, uploads), and from `checkout` if they try to hold it too. Nothing is written. Reading always works, and so do the holder's own writes.

`checkout` and `checkin` are for apps that may edit, `list_checkouts` is for every role. Google Drive only, and no dashboard page for it yet.
