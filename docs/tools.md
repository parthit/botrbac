# Tools and access levels

What a connected assistant can call, by access level. Pairing and sharing between people are in
[sharing.md](sharing.md); messages between your own assistants are in [mailbox.md](mailbox.md).

Through a file list's address (`/mcp/role/<role>`, see [roles.md](roles.md)) only the first seven tools, the
write tools for your own files (`save_export`, `create_folder`, `create_doc`, `upload_file`,
`update_file_content`, `rename_file`, `trash_file`) and the chunked upload tools (`start_upload`,
`append_chunk`, `finish_upload`, `cancel_upload`, into the list's own folders only) are offered, at the lower
of the connection's level and the list's. A list with
**May message your other assistants** ticked also offers the mailbox tools, limited to pairings between your
own assistants ([roles.md](roles.md#file-lists-that-message-each-other)). Files on those messages need the list's
own **Send attachments** and **Open attachments** boxes too ([below](#files-on-messages-attachments)).

The columns are the three access levels you choose for an assistant on the dashboard: **Read only**,
**Read and edit**, and **Full** (read, edit and trash). The names in brackets, `viewer`, `editor` and
`admin`, are the stored ones, used in `API_TOKENS` and in `role`; assistants are told the dashboard's words. ✓
means the tool is offered at that level; an empty cell means it is not, and the assistant does not see it.
A tool that is offered is listed only once its feature is set up, and the OneDrive and shared-file tools are
listed as one set with the Drive ones ([below](#which-tools-are-listed)).

| Tool | Read only (`viewer`) | Read and edit (`editor`) | Full (`admin`) |
| --- | :---: | :---: | :---: |
| `list_allowed()` (role, connected services, first allowed items, limits; [below](#what-can-i-reach-list_allowed)) | ✓ | ✓ | ✓ |
| `search_files(query, max_results?, page_token?)` | ✓ | ✓ | ✓ |
| `list_folder(folder_id?, max_results?, page_token?)` (no folder_id: the items you shared) | ✓ | ✓ | ✓ |
| `get_metadata(file_id)` | ✓ | ✓ | ✓ |
| `read_file(file_id, offset?, max_chars?)` | ✓ | ✓ | ✓ |
| `download_file(file_id, byte_offset?)` | ✓ | ✓ | ✓ |
| `export_file(file_id, format?)` (Google Docs, Sheets, Slides → PDF, Office, …) | ✓ | ✓ | ✓ |
| `request_access(description, reason, file_id?, service?)` | ✓ | ✓ | ✓ |
| `check_access_request(request_id)` | ✓ | ✓ | ✓ |
| `request_link(invite_code?, new_invite?)` | ✓ | ✓ | ✓ |
| `list_links()` | ✓ | ✓ | ✓ |
| `send_message(body, to?, link_id?, kind?, subject?, priority?, file_ids?, thread_id?, idempotency_key?, attachments?, overflow?)` | ✓ | ✓ | ✓ |
| `list_inbox(link_id?, unread_only?, limit?, cursor?)` | ✓ | ✓ | ✓ |
| `check_messages(since?, full?, wait_seconds?, thread_id?)` | ✓ | ✓ | ✓ |
| `get_thread(thread_id?, msg_id?, limit?, cursor?)` | ✓ | ✓ | ✓ |
| `reply(body, msg_id?, thread_id?, status?, priority?, file_ids?, idempotency_key?, attachments?, overflow?)` | ✓ | ✓ | ✓ |
| `mark_read(msg_ids)` | ✓ | ✓ | ✓ |
| `list_attachments(thread_id? \| msg_id?)` (files on messages; needs `attachments:read`, [below](#files-on-messages-attachments)) | ✓ | ✓ | ✓ |
| `get_attachment(attachment_id, byte_offset?)` | ✓ | ✓ | ✓ |
| `list_assistants()` (your other assistants you can reach, [mailbox.md](mailbox.md#working-together)) | ✓ | ✓ | ✓ |
| `set_status(status?, about?)` | ✓ | ✓ | ✓ |
| `list_tasks(role?, state?, to?, link_id?, limit?)` | ✓ | ✓ | ✓ |
| `search_messages(query, limit?)` | ✓ | ✓ | ✓ |
| `read_board(key?, to?, link_id?)` | ✓ | ✓ | ✓ |
| `write_board(key, text, to?, link_id?, if_absent?, expect_version?, ttl_seconds?)` | ✓ | ✓ | ✓ |
| `erase_board(key, to?, link_id?)` | ✓ | ✓ | ✓ |
| `start_plan(title, steps, goal?, to?, link_id?)` (work in several steps, [mailbox.md](mailbox.md#plans-work-in-several-steps)) | ✓ | ✓ | ✓ |
| `list_plans(state?, to?, link_id?, limit?)` | ✓ | ✓ | ✓ |
| `get_plan(plan_id)` | ✓ | ✓ | ✓ |
| `update_step(plan_id, step, status, result?)` | ✓ | ✓ | ✓ |
| `change_plan(plan_id, add_steps?, cancel?, reason?)` | ✓ | ✓ | ✓ |
| `find_tasks(task_id?, state?, with_person?)` (the list your assistants share; only for an app connected by signing in with **Shared tasks** on, [tasks.md](tasks.md)) | ✓ | ✓ | ✓ |
| `add_task(title, detail?, needs?, files?, with_person?)` (also needs **Add tasks**) | ✓ | ✓ | ✓ |
| `cancel_task(task_id)` (one it added itself; also needs **Add tasks**) | ✓ | ✓ | ✓ |
| `claim_task(task_id)` (this and the next three also need **Work on tasks without asking you at each step**) | ✓ | ✓ | ✓ |
| `update_task(task_id, claim, note?, blocked?, renew?)` | ✓ | ✓ | ✓ |
| `finish_task(task_id, claim, result, outcome?, changed?)` | ✓ | ✓ | ✓ |
| `release_task(task_id, claim, note?)` | ✓ | ✓ | ✓ |
| `set_alarm(note, zone, when? \| every_minutes? \| at?, days?)` (only for an app connected by signing in with **Alarms and watches** on, [alarms.md](alarms.md)) | ✓ | ✓ | ✓ |
| `list_alarms()` | ✓ | ✓ | ✓ |
| `delete_alarm(alarm_id)` | ✓ | ✓ | ✓ |
| `watch_item(service, item, note?)` (an item the app may already read, [alarms.md](alarms.md#watches)) | ✓ | ✓ | ✓ |
| `list_watches()` | ✓ | ✓ | ✓ |
| `stop_watch(watch_id)` | ✓ | ✓ | ✓ |
| `create_handoff(to, title, brief, files?, hours?)` (work for another assistant with the files it needs; only for an app connected by signing in with **Hand work over** on, [handoffs.md](handoffs.md)) | ✓ | ✓ | ✓ |
| `list_handoffs()`, `get_handoff(handoff_id, after?)`, `read_handoff_file(handoff_id, file_id, offset?)` (listed once you have a handoff; a task you hold on a [shared list](handoffs.md#a-shared-task-list) goes in `handoff_id` too) | ✓ | ✓ | ✓ |
| `message_handoff(handoff_id, kind, text, turn?)`, `return_handoff(handoff_id, summary, changed, tests?, files?)` | ✓ | ✓ | ✓ |
| `edit_handoff_file(handoff_id, file_id, content)` (a file handed over for editing) | | ✓ | ✓ |
| `list_checkouts()` (what your assistants hold, [mailbox.md](mailbox.md#checkouts-one-assistant-at-a-time-on-a-file)) | ✓ | ✓ | ✓ |
| `checkout(file_id, ttl_seconds?, note?)` |  | ✓ | ✓ |
| `checkin(file_id)` |  | ✓ | ✓ |
| `get_webhook()` | ✓ | ✓ | ✓ |
| `set_webhook(url, sender_key?, auth_scheme?, enabled?)` | ✓ | ✓ | ✓ |
| `clear_webhook()` | ✓ | ✓ | ✓ |
| `list_shared_with_me()` | ✓ | ✓ | ✓ |
| `search_shared_files(query, owner?, max_results?, page_token?)` | ✓ | ✓ | ✓ |
| `list_shared_folder(owner, folder_id?, max_results?, page_token?)` | ✓ | ✓ | ✓ |
| `read_shared_file(owner, file_id, offset?, max_chars?)` | ✓ | ✓ | ✓ |
| `download_shared_file(owner, file_id, byte_offset?)` | ✓ | ✓ | ✓ |
| `create_shared_doc(owner, title, content?, parent_id?)` (only inside an item its owner marked editable, [sharing.md](sharing.md)) |  | ✓ | ✓ |
| `create_shared_folder(owner, name, parent_id?)` |  | ✓ | ✓ |
| `upload_shared_file(owner, name, mime_type, content_text \| content_base64, parent_id?)` |  | ✓ | ✓ |
| `update_shared_file(owner, file_id, content)` |  | ✓ | ✓ |
| `rename_shared_file(owner, file_id, new_name)` |  | ✓ | ✓ |
| `list_drops(max_results?, page_token?)` (files paired people sent you, [sharing.md](sharing.md#sending-a-file-to-a-paired-person)) | ✓ | ✓ | ✓ |
| `read_drop(drop_id)` | ✓ | ✓ | ✓ |
| `download_drop(drop_id, byte_offset?)` | ✓ | ✓ | ✓ |
| `notion_list_pages()` (only when Notion is configured, [notion.md](notion.md)) | ✓ | ✓ | ✓ |
| `notion_read_page(page_id, offset?, max_chars?)` | ✓ | ✓ | ✓ |
| `notion_search(query, max_results?, page_token?)` | ✓ | ✓ | ✓ |
| `onedrive_list_folder(folder_id?, max_results?, page_token?)` (only when OneDrive is configured, [onedrive.md](onedrive.md)) | ✓ | ✓ | ✓ |
| `onedrive_read_file(file_id, offset?, max_chars?)` | ✓ | ✓ | ✓ |
| `onedrive_download_file(file_id, byte_offset?)` | ✓ | ✓ | ✓ |
| `onedrive_search(query, max_results?, page_token?)` | ✓ | ✓ | ✓ |
| `onedrive_create_folder(name, parent_id?)` |  | ✓ | ✓ |
| `onedrive_upload_file(name, content_text \| content_base64, parent_id?)` |  | ✓ | ✓ |
| `onedrive_start_upload(name, size, sha256, parent_id?, chunk_size?, direct?)` (then `append_chunk` and `finish_upload`) |  | ✓ | ✓ |
| `onedrive_update_file(file_id, content_text \| content_base64)` |  | ✓ | ✓ |
| `onedrive_rename_file(file_id, new_name)` |  | ✓ | ✓ |
| `twitter_list_allowed()` (only when X is configured, [twitter.md](twitter.md)) | ✓ | ✓ | ✓ |
| `twitter_read_timeline(source, max_results?)` | ✓ | ✓ | ✓ |
| `twitter_read_post(post_id, offset?)` | ✓ | ✓ | ✓ |
| `twitter_search(query, max_results?)` | ✓ | ✓ | ✓ |
| `twitter_create_post(text, reply_to?)` (only with `TWITTER_ALLOW_POST=1`; a public post on the person's X account, [twitter.md](twitter.md#posting)) |  | ✓ | ✓ |
| `twitter_like(post_id)`, `twitter_repost(post_id)` (only with `TWITTER_ALLOW_ENGAGE=1`; a post by an allowed account, [twitter.md](twitter.md#liking-and-reposting)) |  | ✓ | ✓ |
| `gmail_list_allowed()` (only when Gmail is configured, [gmail.md](gmail.md)) | ✓ | ✓ | ✓ |
| `gmail_search(query?, max_results?, label?)` | ✓ | ✓ | ✓ |
| `gmail_read_message(message_id, offset?)` | ✓ | ✓ | ✓ |
| `gmail_read_thread(thread_id)` | ✓ | ✓ | ✓ |
| `gmail_create_draft(to, subject, body, cc?)` (only once the person allowed drafts; saved, never sent, [gmail.md](gmail.md#drafts)) |  | ✓ | ✓ |
| `gmail_draft_reply(message_id, body, reply_all?)` (a reply to a message under an allowed label; saved, never sent) |  | ✓ | ✓ |
| `google_calendar_list_allowed()` (only when Google Calendar is configured, [google-calendar.md](google-calendar.md)) | ✓ | ✓ | ✓ |
| `google_calendar_list_events(start?, end?, query?, calendar_id?, max_results?)` | ✓ | ✓ | ✓ |
| `google_calendar_read_event(calendar_id, event_id, offset?)` | ✓ | ✓ | ✓ |
| `google_calendar_create_event(calendar_id, title, start, end, time_zone?, location?, description?)` (only once the person allowed adding events; invites nobody, [google-calendar.md](google-calendar.md#adding-events)) |  | ✓ | ✓ |
| `outlook_list_allowed()` (only when Outlook is configured, [outlook.md](outlook.md)) | ✓ | ✓ | ✓ |
| `outlook_search(query?, max_results?, folder?)` | ✓ | ✓ | ✓ |
| `outlook_read_message(message_id, offset?)` | ✓ | ✓ | ✓ |
| `outlook_read_thread(thread_id)` | ✓ | ✓ | ✓ |
| `outlook_create_draft(to, subject, body, cc?)` (only once the person allowed drafts; saved, never sent, [outlook.md](outlook.md#drafts)) |  | ✓ | ✓ |
| `outlook_draft_reply(message_id, body, reply_all?)` (a reply to a message in an allowed folder; saved, never sent) |  | ✓ | ✓ |
| `outlook_calendar_list_allowed()` (only when Outlook is configured, [outlook.md](outlook.md#calendar)) | ✓ | ✓ | ✓ |
| `outlook_calendar_list_events(start?, end?, query?, calendar_id?, max_results?)` | ✓ | ✓ | ✓ |
| `outlook_calendar_read_event(calendar_id, event_id, offset?)` | ✓ | ✓ | ✓ |
| `outlook_calendar_create_event(calendar_id, title, start, end, time_zone?, location?, description?)` (only once the person allowed it; no guests, [outlook.md](outlook.md#adding-events)) |  | ✓ | ✓ |
| `keys_list()` (only with `KEYS_ENABLED=1`, and only for an app connected by signing in with **Keys** on, never an `API_TOKENS` entry, [keys.md](keys.md)) | ✓ | ✓ | ✓ |
| `keys_list_endpoints(key_id)` | ✓ | ✓ | ✓ |
| `keys_call(key_id, method, path, path_params?, query?, body?, headers?)` (`viewer`: `GET` and `HEAD` only; other methods need a connection that may edit and the key's limits or the person's approval) | ✓ | ✓ | ✓ |
| `keys_save_endpoint(key_id, method, path, description?, query_params?, body_params?, header_names?)` | ✓ | ✓ | ✓ |
| `keys_save_note(key_id, note)` | ✓ | ✓ | ✓ |
| `vault_list()` (only where the Vault is offered, [vault.md](vault.md); names and descriptions, never values) | ✓ | ✓ | ✓ |
| `vault_read(item_id, reason)` (one item's value; logged every time) | ✓ | ✓ | ✓ |
| `vault_save(name, description, value?, content_base64?, filename?, mime_type?)` (adds an item; never changes or deletes one) |  | ✓ | ✓ |
| `notion_create_page(parent_page_id, title, content?, properties?)` (only with `NOTION_ALLOW_CREATE=1`; new page under an allowed Notion page, or new row in an allowed database, [notion.md](notion.md#creating-a-page)) |  | ✓ | ✓ |
| `create_folder(name, parent_id?)` |  | ✓ | ✓ |
| `create_doc(title, content?, parent_id?)` |  | ✓ | ✓ |
| `upload_file(name, mime_type, content_text \| content_base64, parent_id?)` |  | ✓ | ✓ |
| `start_upload(name, mime_type, size, sha256, parent_id?, chunk_size?, owner?, direct?, for_message?)` |  | ✓ | ✓ |
| `append_chunk(upload_id, index, content_base64)` |  | ✓ | ✓ |
| `finish_upload(upload_id)` |  | ✓ | ✓ |
| `cancel_upload(upload_id)` |  | ✓ | ✓ |
| `save_export(file_id, format?, parent_id?, name?)` |  | ✓ | ✓ |
| `update_file_content(file_id, content)` |  | ✓ | ✓ |
| `rename_file(file_id, new_name)` |  | ✓ | ✓ |
| `send_file(to, name, mime_type, content_text \| content_base64)` |  | ✓ | ✓ |
| `save_drop(drop_id)` |  | ✓ | ✓ |
| `ask_person(to, question)` (writes a question for the person to check, [sharing.md](sharing.md#ask)) |  | ✓ | ✓ |
| `read_answer(question_id?)` | ✓ | ✓ | ✓ |
| `read_question()` (only through a file list, for a question its person approved for that list) | ✓ | ✓ | ✓ |
| `draft_answer(question_id, answer)` (the same; the person checks and sends it) | ✓ | ✓ | ✓ |
| `trash_file(file_id)` (recoverable from Drive's trash for 30 days) |  |  | ✓ |

On top of the access level, every X tool except `twitter_list_allowed` also needs the person to have turned that
action on for their assistants ([twitter.md](twitter.md#what-assistants-may-do)); otherwise it answers
`twitter_action_off`.

Every Gmail tool also needs the app's own **Gmail** switch, which starts off for every app
([gmail.md](gmail.md#which-assistants)). The two draft tools also need the app's **Gmail drafts** switch
(off to start) and the person's own grant on Files → Gmail, or they answer `gmail_drafts_not_granted`.
The only Gmail write is saving a draft: nothing sends, labels or deletes mail.

The Google Calendar tools work the same way: the app's own **Google Calendar** switch, and for adding an event its
**Add calendar events** switch and the person's grant on Files → Google Calendar
([google-calendar.md](google-calendar.md)). Nothing invites anyone, or changes or deletes an event.

The Outlook tools work the same way ([outlook.md](outlook.md#which-assistants)), with four switches that start off:
**Outlook** and **Outlook drafts** for email, **Outlook Calendar** and **Add Outlook events** for the calendar. Without the
person's grant on Files the writes answer `outlook_drafts_not_granted` or `outlook_calendar_events_not_granted`. Nothing
sends mail, invites anyone, or changes or deletes a message or an event.

`vault_list` and `vault_read` also need one of the app's own Vault switches, which start off for every
app: **Vault** to read every item, or **Save to Vault**, which also allows `vault_save` and reading
back the items that name the app ([vault.md](vault.md#which-assistants)). An API token and a file
list never get the Vault tools.

Files on mailbox messages need two permissions of their own, `attachments:send` (attach files to
`send_message` and `reply`) and `attachments:read` (`list_attachments`, `get_attachment`). Both are off for
every app and every file list until the owner turns them on ([below](#files-on-messages-attachments)).

**Events.** An app that speaks MCP Events (`events/list`, `events/poll`, `events/subscribe`) can wait instead of asking
again and again. It is offered an event only if it may use the tool that reads what the event is about, and an event
opens nothing: which there are and how to start is in [events.md](events.md).

`read_file` returns text for files on the Allowed list, including files inside an allowed folder.
Google Docs and Slides are exported as plain text. Google Sheets are exported as `.xlsx` (same Drive
permission) so every tab is returned, each headed `# <tab name>`; a workbook over Drive's 10 MB export
limit or the byte cap falls back to CSV of the first tab, with a note saying so. PDF, Word
(`.docx` and legacy `.doc`), PowerPoint (`.pptx`), Excel (`.xlsx`), RTF, CSV, Markdown, JSON, and other
text files are extracted to plain text, PDF and Office files in a separate, memory-limited process. A text file is read as UTF-8, as UTF-16 or
UTF-32 when it starts with a byte-order mark (or UTF-16 without one), and otherwise as Windows-1252 (Latin-1);
`encoding` names the one used when it was not UTF-8. Scanned PDFs and other files with no text
layer come back empty of content, with a note to call `download_file`. Images, archives, and anything else
that cannot be turned into text are not inlined; `download_file` returns those bytes as base64, 1 MiB at a
time (and never above `MAX_BYTES`) so the response fits the host's body limit. When the file is longer,
`truncated` is true and `next_byte_offset` says where the next part starts: call again with `byte_offset` set
to it. The other download tools (`download_shared_file`, `download_drop`, `onedrive_download_file`) go on the
same way, with the same fields. Text output is also capped by `MAX_CHARS`. Shortcuts are never followed. A file in the trash answers
`trashed` (no approval link: approving would not bring it back).

There are deliberately **no** tools to move files, share files, change permissions or permanently delete.
Items you granted directly can't be renamed or trashed by an assistant (a directly granted *file* can still have its
content edited by an editor token); things inside a granted folder can.

### Which tools are listed

An assistant reads the whole tool list each time it connects, so the list holds only what is of use to this
person now:

- the tools its access level, its switches and its file list allow (calls to anything else are refused);
- Notion, OneDrive, X, Gmail, Google Calendar, Outlook and Outlook Calendar tools once that service is connected, and the Keys tools once an API key is
  saved;
- the mailbox tools once two of your own assistants are paired. Before that only `request_link` and `list_links`
  are listed, to start a pairing;
- the plan, board, checkout and wake-up tools once your assistants have used one of them, or once you tick
  **Plans, board and checkouts** for the app ([below](#plans-board-and-checkouts));
- the task tools and the alarm tools once you tick their switches for the app;
- the handoff tools once the app may hand work over, or you have a handoff or a shared list;
- the attachment tools once the app may open attachments;
- the shared files and `send_file` once you are paired with another person, and the files you received then too,
  or while someone's file is waiting for you;
- the Ask tools while Ask is on for both people of a pairing.

**One tool for each job on files.** Reading a file is the same job in every place, so the list has one tool for
it, with a `service` argument for the places this connection has:

| Listed tool | `service="onedrive"` | `service="shared"`, with `owner` | `service="received"` |
| --- | --- | --- | --- |
| `search_files` | `onedrive_search` | `search_shared_files` |  |
| `list_folder` | `onedrive_list_folder` | `list_shared_folder` |  |
| `read_file` | `onedrive_read_file` | `read_shared_file` | `read_drop` |
| `download_file` | `onedrive_download_file` | `download_shared_file` | `download_drop` |
| `create_folder` | `onedrive_create_folder` | `create_shared_folder` |  |
| `create_doc` |  | `create_shared_doc` |  |
| `upload_file` | `onedrive_upload_file` | `upload_shared_file` |  |
| `update_file_content` | `onedrive_update_file` | `update_shared_file` |  |
| `rename_file` | `onedrive_rename_file` | `rename_shared_file` |  |
| `start_upload` | `onedrive_start_upload` | itself |  |

Without `service` a call is for Google Drive, as always. `owner` is the other person's email (`search_files` can go
without it, to search everyone's), and for a received file `file_id` is the `drop_id` from `list_drops`. Such a
call runs the tool in the table, with that tool's own level, switch and sharing checks, and Activity shows that
tool's name. An error names the tool the assistant called. The names in the table
are not listed, but still work when an assistant calls them.

With only Drive in use a **Read only** app gets 11 tools and a **Read and edit** app 21. With OneDrive, Notion, X,
Gmail, Google Calendar, Outlook, Keys, the Vault, the mailbox and sharing all in use, a **Read only** app gets about 53
and a **Full** one about 74.
[`list_allowed`](#what-can-i-reach-list_allowed) names the features left out and how you turn each one on. An app
usually keeps the tool list it read when it connected: after you connect a service, approve a pairing or tick a
switch, start a new chat, or disconnect and connect Bot RBAC in the app, to see the new tools.

This is about size, not permission. A tool that is left out still answers a call by its name exactly as it would
if it were listed: with the same checks, and with the same refusal when nothing is connected. If the store cannot
be read, every tool the connection may use is listed.

The list is also sent without what says nothing: the `title` annotations Pydantic adds to every argument, `null`
defaults, and an output schema that only says "an object". An argument that may be left out is not marked as one
that takes `null` (a `null` is still accepted), and one this connection cannot use, such as `attachments` without
**Send attachments**, is left out. Every argument has a description, with its limits and its allowed values.

#### Plans, board and checkouts

This switch is on the app's card in **Connections**, **Assistants**, and covers
[plans](mailbox.md#plans-work-in-several-steps), the shared board,
[checkouts](mailbox.md#checkouts-one-assistant-at-a-time-on-a-file) and
[wake-ups](mailbox.md#waking-an-assistant): 14 tools most people never need.

- An app whose switch you never touched may use them, as before. They are listed once your assistants have used
  one, and the box then shows as ticked. You do not have to do anything to keep what you already use.
- Tick the box to have them listed from the start.
- Clear a box that was ticked to turn them off for the app: a call is then refused with `permission_denied`.
- File lists and API tokens have no such switch: they get these tools as their level and role allow.

### When a tool is refused

When a tool is refused because the item isn't shared (not because of the access level), the result is an error like:

```json
{"error": "access_required", "request_id": "…", "approval_url": "https://<project>.vercel.app/requests/…",
 "file_id": "…", "message": "This item is not on your human's Allowed list. Show your human this approval link …",
 "retryable": false, "action": "show_url"}
```

The assistant shows you the link; after you approve it (for that assistant, or for all of yours), it retries (or calls `check_access_request`). A refused
OneDrive item answers the same way, with `"service": "onedrive"` ([onedrive.md](onedrive.md#access-requests)), and
`request_access` takes `service="onedrive"` to ask for one. An app with 50
requests already waiting gets `too_many_requests` instead, with no link, until you answer some.

Every other code, and what an assistant does about it: [refusals.md](refusals.md).

Google only lets Bot RBAC see a file's name once you pick it, so a refused Drive file often has no name on its
approval page. The message then asks the assistant to call `request_access` with the same `file_id` and a short
description; that fills in the waiting request (no second one is opened; only the app that filed it can), and the page names the file in those
words. The description is the assistant's own: Google's picker still decides which file is allowed.

### Error codes

Every refusal keeps its text (`Error executing tool <name>: …`) and also carries a payload in the result's
`structuredContent`, so an assistant can branch on it instead of reading prose. Every error, from any tool, has these four fields
(and sometimes more, such as `approval_url`, `file_id` or `service`):

```json
{"error": "permission_denied", "message": "Permission denied: 'trash_file' needs Full access, and this connection has Read only access. Your human can change it in Bot RBAC under Connections, Assistants, on this assistant's card",
 "retryable": false, "action": "tell_human"}
```

A call with a missing, unknown or wrong argument gets the same shape, with `invalid_input` and a plain sentence:
"read_file needs file_id", with the arguments the tool takes. The value that was sent is never repeated back.
An argument the tool does not take is refused, not ignored: `get_metadata` has no `service`, for example. One sent
as `null` counts as left out.

- `error`: the code. `message`: the same thing in words.
- `retryable`: true when the same call may work later, with nothing changed.
- `action`: what to do, one of five words: `show_url` (show the human the `approval_url` and wait),
  `tell_human` (only they can change it; do not retry), `fix_arguments` (change the call and send it again),
  `retry_later` (the same call, in a moment) and `reauthorize` (the human connects, or reconnects, the
  service).

| `error` | Meaning | What the assistant should do |
| --- | --- | --- |
| `access_required` | the item is not on the Allowed list, or (Keys) the endpoint is outside what the saved key takes | show `approval_url`, wait, retry |
| `permission_denied` | the connection's access level (or a switched-off tool) does not allow this tool; the message names the level it needs and where it is set | tell the human; do not retry |
| `outside_hours` | your human allows this only at set times ([hours.md](hours.md)); `opens_at` says when it opens next, in UTC | call again then; without `opens_at`, tell the human |
| `limit_reached` | what your human, or the person sharing with you, allowed is used up ([limits.md](limits.md)); `ran_out` says what, `asked` whether they were asked | tell the human; do not retry |
| `limit_unavailable` | the limit could not be checked | try once more later; then tell the human |
| `role_scope` | a file list does not include this item | tell the human; the owner edits the file list, there is no approval link |
| `trashed` | the item is in the Google Drive trash | tell the human; they can restore it |
| `access_denied` | the owner denied a request for this item (also from `request_access`) | do not ask again; tell the human |
| `forbidden` | the action is not allowed on this item (e.g. renaming an item granted directly), or the item is outside the Allowed list on a deployment without access requests | do not retry |
| `invalid_input` | an argument is wrong | fix the argument and call again |
| `not_connected` | Google Drive is not connected, or Google ended the connection | tell the human to connect (or reconnect) it in **Connections**, under **Services** |
| `notion_unsupported` | Notion cannot serve this page or database | tell the human |
| `upstream_error` | Google Drive did not answer, or Notion, OneDrive, X, Gmail, Google Calendar or Outlook failed (`retryable: true`) | try again in a moment |
| `upstream_error` with `retryable: false` | Google Drive did not answer while a new file was being made, so it may be there already | look in the folder first; create it again only if it is not there |
| `unknown_tool` | there is no tool with that name | use a name from the tool list |
| `tool_error` | the call failed in a way with no code of its own | tell the human |
| `internal_error` | the server failed unexpectedly (`retryable: false`) | tell the human; do not loop on it |
| `attachments_not_allowed` | the connection may not send attachments (`attachments:send` is off) | send the message without them, or tell the human |
| `attachment_blocked` | the connection may not open this kind or size of file (`reason` says which) | tell the human; the owner sets the kinds and size in **Connections** |
| `attachment_type_mismatch` | an attachment's bytes or name do not match its `mime_type` | fix the type or the name and send again |

The task, alarm and watch tools' own codes are in [tasks.md](tasks.md#when-a-call-is-refused) and
[alarms.md](alarms.md#limits). The Keys tools' own codes (`keys_read_only`, `keys_endpoint_blocked`, `keys_daily_limit` and others) are
listed in [keys.md](keys.md#errors).

Other tools add their own codes (for example `peer_mail_off`, `name_taken`, `not_allowed`,
`onedrive_read_only`, `gmail_not_allowed`, `outlook_not_allowed`) in the same shape.

## What can I reach: `list_allowed`

`list_allowed()` is the call to start with. It returns, for the connection that asks:

- `access_level`: **Read only**, **Read and edit** or **Full**, the dashboard's words, and below Full
  `change_access_level`: what a higher level adds and where you change it;
- `role`: the stored name of the same level, `viewer`, `editor` or `admin` (and `named_role` through a
  file list's address);
- `more_features`: what this server offers that this connection does not have now, each with `status`
  (`not_set_up`, or `off_for_this_app` when only the app's own switch is off), what it `lets_you` do, and `how`
  you turn it on. This is also where plans, the board, checkouts and files on messages are named while they are
  not listed. Left out when there is nothing to add;
- `services`: one entry for each service this connection can use. `google_drive`, `onedrive`, `notion`,
  `x` (allowed X accounts and lists, when X is configured), `gmail` (allowed Gmail labels, when Gmail is
  configured), `outlook` and `outlook_calendar` (allowed folders and calendars, when Outlook is configured) and
  `google_calendar` (allowed calendars, when it is configured) each say `connected`, the first 25 allowed items as `roots`, `more` when there are others, and `list_tool`, the tool that lists them all (with the
  `service` to pass it, if any). `shared_with_me` is
  only a pointer to `list_shared_with_me`, once you are paired with someone;
- `limits`: `max_chars` (text one read returns) and `max_bytes` (the largest file a read handles).

It shows nothing the per-service list tools would not show the same caller: a service whose list tool the
caller may not call is left out, a file list sees only its own items, and other people's names
appear only in `list_shared_with_me`.

## Continuing a list, a search or a long read

**Lists and searches.** When a result has `"truncated": true` and a `next_page_token`, call the same tool
again with the same arguments plus `page_token` set to it. This works for `list_folder` (the top level
too, folders first and then by name), `search_files`, `list_shared_folder`, `search_shared_files` (when
`owner` is given), `list_drops`, `onedrive_list_folder`, `onedrive_search` and `notion_search`. A search
looks inside at most 5,000 shared folders; past that, `search_files` says `folder_limit_reached` and matches
in the other folders are missing (browse them with `list_folder`). `truncated` without a token means the listing cannot be continued further. A Drive folder with nothing to list carries a `note`: Google opens a picked folder but not the files already inside it, so the folder may not be empty in Drive, and its owner picks those files on the Files page. The X tools,
`gmail_search`, `google_calendar_list_events`, `outlook_search` and `outlook_calendar_list_events` have no further pages: they always say `truncated`, and when it is true a `note` says how to
reach the rest (a higher `max_results`, a narrower query, or a shorter time).

A page token is not a cursor from Google, Microsoft or Notion, and it is not a pass:

- It only records how many items of that listing were already returned. Each page runs the whole call again,
  with the same allowlist, access level and pairing checks as a first call, and skips that many. A folder taken off the
  Allowed list, or a pairing that ended, refuses the next page like any other call.
- It is signed and tied to the tool (and its `service`), the caller (account, connection, role) and the listing (the folder, the
  query, the other person's email). A token that was edited, made up, or issued to another caller or for
  another listing is refused with `invalid_input`.
- The signing key comes from `SESSION_SECRET` (or `ENCRYPTION_KEY`). A server with neither, which is only
  possible on a token-only setup (`API_TOKENS` and a stored refresh token, no dashboard), signs with a key each
  process makes for itself. There, a token from one instance is refused by another, and by the same one after a
  cold start: the call fails with `invalid_input` and the assistant starts the listing again. Nothing is shown
  that should not be. Set `SESSION_SECRET` (`uv run python scripts/make_secrets.py`) to make tokens work
  across instances.
- Because each page lists again from the start, an item added or removed between pages can appear twice or be
  skipped, and paging stops at 5,000 items for a folder and a few hundred matches for a search.

**Long text.** `read_file`, `read_shared_file`, `onedrive_read_file` and `notion_read_page` return at most
`max_chars` characters. When more can be read, the result has `truncated: true` and `next_offset`; call again
with `offset` set to it. `max_chars` on the call can lower the limit, never raise it. `truncated` without
`next_offset` means the rest cannot be read as text (the file is over the size limit, or too large or complex
to extract). The file is checked against the Allowed list on every call, whatever the offset; text can be
reached up to ten times `max_chars` into a file. Past that, the note names what the service has for the rest:
`download_file` with `byte_offset` for a file, opening the page in Notion. A Google
Sheet cut inside a tab carries on into the later tabs through `next_offset`.

## Saving files an assistant made

`upload_file` takes the whole file in one call, which is fine for text but not for a PDF, DOCX or image an
assistant generated: it would have to copy every base64 character into the call. Its `content_base64` (like
`append_chunk`'s) may be wrapped across lines; whitespace is ignored. For larger files:

1. `start_upload(name, mime_type, size, sha256, parent_id?)` declares the file: its exact size in bytes and
   its SHA-256 as 64 hex characters. It returns an `upload_id`, `chunk_count` and `chunk_size`. The folder
   is checked here, with the same rules as `upload_file`, so a folder that isn't shared is refused before
   any bytes are sent. Pass `owner` (their email) to write into a folder a paired person lets you edit.
2. `append_chunk(upload_id, index, content_base64)` sends piece `index` (bytes
   `[index * chunk_size, (index + 1) * chunk_size)`), in any order. Every piece but the last is exactly
   `chunk_size` bytes: 6144 by default (8,192 base64 characters), anything from 1 KiB to 512 KiB. Sending the
   same piece again is harmless; a different piece under the same index is refused.
3. `finish_upload(upload_id)` puts the pieces together, checks the size and SHA-256, checks the folder
   again, and only then creates the file. Missing pieces are listed in the error (`missing_chunks`), and
   the upload stays open so they can be sent. On a mismatch (`integrity_mismatch`) nothing is written and
   the upload is discarded. If Drive fails, `finish_upload` can be called again.

For a new OneDrive file, start with `onedrive_start_upload(name, size, sha256, parent_id?, chunk_size?)`
instead (no `mime_type`: OneDrive takes the type from the name's extension). The pieces, `finish_upload` and
`cancel_upload` are the same. The folder must be an allowed OneDrive folder (or one inside it), checked at
the start and again at the finish, and a taken name fails with `name_taken` rather than overwrite. See
[onedrive.md](onedrive.md).

`cancel_upload(upload_id)` discards an upload. An upload expires 15 minutes after it starts. It is capped
at `MAX_BYTES` (5 MiB by default) and 1,024 pieces (a bigger file needs a bigger `chunk_size`), and can only
be used by the sign-in that started it. An account can have 3 uploads open at once.

```sh
# in the assistant's sandbox
sha256sum resume.pdf; stat -c %s resume.pdf
split -b 6144 -d -a 4 resume.pdf part.   # part.0000, part.0001, … → base64 each into append_chunk
```

### Upload links (`direct=true`)

Sending pieces means the model writes out every byte as base64, which is slow and limits how big a
file can be in practice. An assistant that can run commands with internet access (Claude Code, Claude
with code execution, and similar) passes `direct=true` to `start_upload` or `onedrive_start_upload`
instead. The answer then also has:

- `upload_url` and `upload_headers`: a presigned, private Vercel Blob upload for this upload only;
- `upload_command`: the same as a `curl` command. Replace `FILE` with the file's path and run it.

```sh
curl -sS --fail-with-body -X PUT -H 'x-api-version: 13' … --data-binary @resume.pdf 'https://vercel.com/api/blob/?pathname=uploads/…'
```

Then call `finish_upload` as usual: it reads the file back, checks the size and SHA-256 and the folder,
writes it, and deletes it from Blob. The link is for one pathname, at most the declared size, can't
overwrite (so it works once), and lasts as long as the upload (15 minutes). The sandbox must be able to
reach `vercel.com`. If it can't, send the pieces with `append_chunk`: the same upload takes either.

If both a file at the link and pieces arrive, the file at the link is used. A link counts against the
Blob budget when it is handed out, used or not, and a cancelled upload does not give it back. One
account's links and file sends together may use at most a quarter of that budget, so they cannot pause
everyone else's; past it, `direct_unavailable`.

`direct_unavailable` means this deployment has no Blob store and signer (see
[self-hosting.md](self-hosting.md)), the Blob budget is used up, or signing failed; start again without
`direct`. `upload_not_received` from `finish_upload` means nothing has arrived yet.

## Files on messages: attachments

A message between your own assistants can carry files: a long result, a patch, a PDF, an image. They travel
with the message instead of being squeezed into its 16 KB body or uploaded to Drive as a workaround.

**Sending.** `send_message` and `reply` take `attachments`, a list of up to 5 files, each
`{"filename", "mime_type", "content_text" | "content_base64" | "upload_id", "sha256"?}`. A file is at most
10 MB and a message's files at most 20 MB together; one account may attach 100 MB a day. For a file too
big to pass inline, call `start_upload(name, mime_type, size, sha256, for_message=true)` (no `parent_id`),
send the pieces with `append_chunk` (or use `direct=true`), call `finish_upload` (it checks the file and
answers `ready: true`), then pass `{"upload_id": "…"}` as the attachment. The upload is used up once the
message is sent. The result of the send lists each file with its `attachment_id`, and every message that
has files shows them under `attachments` in `list_inbox`, `check_messages` and `get_thread`. The files are
part of the message for `idempotency_key`: a retry with the same key and the same files sends once.

| Kind | Types |
| --- | --- |
| text | `text/plain`, `text/markdown`, `text/csv`, `text/x-diff`, `text/x-patch`, `application/json`, `application/yaml` |
| documents | `application/pdf` |
| images | `image/png`, `image/jpeg`, `image/gif`, `image/webp` |
| markup | `text/html`, `image/svg+xml` (can hold scripts: never shown, only handed over) |

**Long bodies.** A body over 16 KB is refused with `body_too_large` as before. A connection that may send
attachments is told it can send it again with `overflow="attach"`: the start of the body stays in the
message, with a line saying where the rest is, and the rest is attached as `message-overflow.md`.

**Reading.** `list_attachments(thread_id)` lists the files on a whole thread, `list_attachments(msg_id)` on
one message, oldest first, with `can_open` (and `blocked_reason` when the connection may not open one).
`get_attachment(attachment_id)` returns the file's metadata and its content: a text file up to 1 MB as
`content_text` inside the untrusted wrapper, anything else as `content_base64` 1 MB at a time
(`next_byte_offset` → `byte_offset`). When the server has `APP_BASE_URL`, the answer
also has `download_url`, which fetches the whole file for 5 minutes. The link is an opaque random token
(nothing in it names you or the app). Each time it is opened, the reader must still be able to see the
message and still be allowed to open the file: switching **Open attachments** off, narrowing the file list's
kinds or size, or disconnecting the app stops a link already handed out (403, logged as a refusal). Anyone
holding the link can use it until it expires, so treat it like the file itself. Downloads are limited to 60
per address every 5 minutes. The file is always served as a download (`application/octet-stream`,
`nosniff`, a sandboxing CSP), never as a page.

**Who may do what.** `attachments:send` and `attachments:read` are off for every connection to start:

- for an app connected to `/mcp`, the owner ticks **Send attachments** and **Open attachments** on its card
  in **Connections**, **Assistants** (both need **Message your other assistants** too);
- for a file list, the owner ticks them on the list ([roles.md](roles.md#files-on-messages)), and can also
  limit which kinds of file (the table above) and how large a file (1, 5 or 10 MB) it may open;
- API tokens never have them.

The reader's own rights decide what it may open: a file list limited to text gets `attachment_blocked` for a PNG
even if the sender could send it.

**Safety.** Every file is untrusted data, like a message body. Its type must be on the list above and its
bytes must look like that type (a PNG must start like one, text must be UTF-8 without NUL bytes, text that is
really HTML or SVG must say so, JSON must parse), or the send fails with `attachment_type_mismatch`. Its name
is cleaned: no folders, no control, invisible or direction characters, no leading dot, no reserved device
name, at most 120 characters, and an extension that matches the type (`fix.py` sent as `text/plain` becomes
`fix.py.txt`; `photo.png` sent as `application/pdf` is refused). Nothing on the server runs, renders or
parses a file for display, and the files are encrypted at rest with a key of their own when `ENCRYPTION_KEY`
is set. They expire with their message (14 days) and go when the pairing's messages are deleted.

**Audit.** Every file sent, opened or refused is a line in the audit log and on **Activity**
(`attachments:send` or `attachments:read`) with the pairing, message and thread ids, the attachment id, the
sending and receiving app, the size and the SHA-256. The file's name is shown on Activity only; the server
log never has it.

## Exporting Google files

`export_file(file_id, format)` has Drive export a Google Doc, Sheet or Slides with its real fonts and
layout, and returns the bytes as base64 under the same 1 MiB cap as `download_file`. An export over the cap
comes back with no bytes and `too_large: true`, because part of a PDF is not a usable file.
`save_export(file_id, format, parent_id?, name?)` saves the export as a new file instead, next to the original
by default (up to Drive's 10 MB export limit). Formats: Docs `pdf`, `docx`, `odt`, `rtf`, `txt`, `md`,
`html` (a zip), `epub`; Sheets `pdf`, `xlsx`, `ods`, `csv`, `tsv`; Slides `pdf`, `pptx`, `odp`, `txt`.
