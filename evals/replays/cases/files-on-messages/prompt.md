Let one of a person's assistants hand a file to another through the mailbox, instead of squeezing it into the message body or going through Drive.

`send_message` and `reply` take `attachments`, a list of `{filename, mime_type, content_text | content_base64}`: up to 5 files and 3 MB a message, and 100 MB a day for one account across all its assistants. Over the day's amount the send is refused with `rate_limited`, like the hourly message limits. Take plain text, Markdown, CSV, JSON, PDF, PNG and JPEG for now. The content has to be what `mime_type` says it is: a PNG sent as a PDF, or a program renamed to `.txt`, is refused with `attachment_type_mismatch`.

The result of the send, and the message wherever it is read, list each file under `attachments` with `attachment_id`, `filename`, `mime_type` and `size`. A new tool, `get_attachment(attachment_id)`, opens one: `content_text` for the text types, `content_base64` for the others, and a `download_url` so the person can save the file from a browser without signing in. The link expires after 5 minutes.

Which assistants may do this is the owner's choice: two new switches per app beside the Gmail ones, `attachments_send` and `attachments_read`, both off for every app, including the ones already connected. Without the first, a send with files is refused with `attachments_not_allowed`; without the second, the app does not have `get_attachment`. File lists (named roles) and API tokens get neither for now.

A file is untrusted the way a message body is, and it is stored and deleted along with its message.
