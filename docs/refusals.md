# Refusals

Every error code a tool can answer an assistant with, what it means and what to do about it. The
code is a stable word to branch on. The message beside it is for reading, and its wording can change.

On this page: [The shape of a refusal](#the-shape-of-a-refusal) · [What to do](#what-to-do) · [Every tool](#every-tool) · [Files and access requests](#files-and-access-requests) · [Uploads](#uploads) · [Mailbox](#mailbox) · [Shared tasks](#shared-tasks) · [Handoffs](#handoffs) · [Sharing with another person](#sharing-with-another-person) · [Vault and Keys](#vault-and-keys) ·
[Connected services](#connected-services) · [Not on this page](#not-on-this-page)

## The shape of a refusal

A refused call is an MCP error result. Its `structuredContent` always has these four fields, and
sometimes more (an `approval_url`, a `link_id`, when to come back):

```json
{
  "error": "access_required",
  "message": "This item is not on your human's Allowed list. Show your human this approval link…",
  "retryable": false,
  "action": "show_url"
}
```

The text content says the same, for apps that read only text. A code this page does not have still
carries all four fields, so an app can act on `action` alone.

## What to do

`action` is one of five words:

| `action` | The assistant |
| --- | --- |
| `show_url` | Shows its human the `approval_url`, waits, then makes the same call again |
| `tell_human` | Says what happened. Only the human can change it, or nobody can. Never a reason to try again in a loop |
| `fix_arguments` | Changes the call, or uses the tool the message names |
| `retry_later` | Makes the same call again after a wait. `retryable` is true only here |
| `reauthorize` | Asks its human to connect the service, or sign in, again |

The tables give the action a code has by itself. One call can say otherwise: a failure that may pass
is sent with `retryable: true` and `retry_later`, and one that may already have been done with
`tell_human`, so it is not done twice. Go by the `action` in the answer.

## Every tool

Before a tool does anything, and whatever it is.

| `error` | When | `action` |
| --- | --- | --- |
| `permission_denied` | The connection may not use this tool: its access level is too low, its switch is off, or it is on a file list that leaves the tool out. Also: something only your human may change. The message says which, and where it is changed | `tell_human` |
| `outside_hours` | Outside the [hours](hours.md) your human set for this assistant or this item. The payload says when it opens, if it does | `tell_human` |
| `role_scope` | The item is not on this connection's [file list](roles.md) | `tell_human` |
| `forbidden` | Not open to this kind of connection, such as an API token where an assistant that signed in is needed | `tell_human` |
| `person_only` | Only your human can do this, on the dashboard | `tell_human` |
| `unauthenticated` | The connection has no Google account behind it, or its sign-in ended | `reauthorize` |
| `not_connected` | Google Drive is not connected for this person, or Google ended the connection | `reauthorize` |
| `not_configured` | This server does not have that part set up | `tell_human` |
| `invalid_input` | An argument is missing, too long or the wrong shape. The message names it | `fix_arguments` |
| `unknown_tool` | No tool of that name is offered to this connection | `fix_arguments` |
| `limit_reached` | A [limit](limits.md) your human set is used up. With **Ask me** they get one Inbox item | `tell_human` |
| `limit_unavailable` | A limit is set and could not be checked, so nothing was done | `retry_later` |
| `rate_limited` | Too many calls of this kind in the hour or day. The message gives the number | `retry_later` |
| `busy` | Something else is changing the same record right now | `retry_later` |
| `retry` | The record changed while the call ran. Read it again, then try | `retry_later` |
| `upstream_error` | Google, Microsoft, Notion or X failed in a way that is likely to pass | `retry_later` |
| `internal_error` | The server failed. Its logs have the cause | `tell_human` |

## Files and access requests

[tools.md](tools.md), [faq.md](faq.md#everyday-use).

| `error` | When | `action` |
| --- | --- | --- |
| `access_required` | The item is not on the Allowed list (or, for a Key, the endpoint is not approved). The payload has `approval_url` and `request_id` | `show_url` |
| `access_denied` | Your human denied this item. Do not ask again | `tell_human` |
| `too_many_requests` | Too many requests from this assistant already wait for your human, so no new one was made | `tell_human` |
| `not_found` | No such item, message, plan, task, note or handoff for this caller. The same answer is given for one that exists and is not yours | `fix_arguments` |
| `trashed` | The file is in the trash | `tell_human` |
| `shared_with_you` | The file is another person's, shared through a pairing. The message gives the call that reads it | `fix_arguments` |
| `checked_out` | Another of your human's assistants holds the item, a folder above it, or something in it ([checkouts](mailbox.md#checkouts-one-assistant-at-a-time-on-a-file)) | `retry_later` |
| `checkout_unknown` | The item is nested too deeply to tell whether a folder above it is held, and something is held | `retry_later` |
| `too_many_checkouts` | This assistant holds as many items as it may. Check one in first | `fix_arguments` |

## Uploads

[tools.md](tools.md).

| `error` | When | `action` |
| --- | --- | --- |
| `too_large` | The file or value is over the size limit in the message | `fix_arguments` |
| `too_many_uploads` | Too many uploads are open, or were started in a short time | `fix_arguments` |
| `upload_not_found` | No open upload with that id: it expired, finished or was cancelled | `fix_arguments` |
| `upload_not_received` | Nothing has arrived for this upload yet | `fix_arguments` |
| `upload_busy` | The upload is being finished by another call | `retry_later` |
| `upload_unavailable` | The uploaded file could not be read from storage just now | `retry_later` |
| `invalid_chunk` | A chunk has the wrong index, size or encoding | `fix_arguments` |
| `chunk_conflict` | That chunk already arrived with different content | `fix_arguments` |
| `missing_chunks` | Some chunks have not arrived | `fix_arguments` |
| `integrity_mismatch` | The content does not match the size or sha256 that was declared | `fix_arguments` |
| `direct_unavailable` | This server cannot take the file straight into storage. Start again without `direct` | `fix_arguments` |

## Mailbox

[mailbox.md](mailbox.md).

| `error` | When | `action` |
| --- | --- | --- |
| `link_pending` | The pairing is not approved yet, or nobody joined the invite | `tell_human` |
| `link_revoked` | The pairing was turned off or denied | `tell_human` |
| `peer_mail_off` | The pairing is with another person. Mail only goes between one person's own assistants | `tell_human` |
| `invite_not_found` | No invite has that code | `fix_arguments` |
| `invite_taken` | The invite was already used | `tell_human` |
| `already_paired` | These two are already paired. The payload has that pairing's `link_id` | `fix_arguments` |
| `ambiguous` | Two pairings are with an assistant of that name. Pass `link_id` | `fix_arguments` |
| `body_too_large` | The message is over 16 KB | `fix_arguments` |
| `idempotency_conflict` | That `idempotency_key` was used with a different message | `fix_arguments` |
| `thread_mismatch` | The `thread_id` is used on more than one pairing, or the message is in another thread | `fix_arguments` |
| `invalid_cursor` | The paging cursor is not valid. Call again without it | `fix_arguments` |
| `invalid_state` | The call does not fit the state the thing is in: a pairing not approved, a step already done, a handoff that is over. The message says which | `fix_arguments` |
| `not_a_request` | `status` was given on a thread that did not start with a request | `fix_arguments` |
| `task_exists` | The thread already carries a request | `fix_arguments` |
| `task_closed` | The request or task is finished or cancelled | `fix_arguments` |
| `attachments_not_allowed` | **Send attachments** is off for this connection | `tell_human` |
| `attachment_blocked` | The file's type or content is one that is never sent on | `tell_human` |
| `attachment_too_large` | One file is over 10 MB | `fix_arguments` |
| `attachments_too_large` | The files of one message are too large together | `fix_arguments` |
| `attachment_type_mismatch` | The content, the name and the `mime_type` do not agree | `fix_arguments` |
| `attachment_type_unsupported` | That `mime_type` cannot be attached | `fix_arguments` |
| `too_many_attachments` | More than 5 files on one message | `fix_arguments` |
| `link_expired` | The download link has run out | `tell_human` |
| `board_full` | The board holds 50 notes | `tell_human` |
| `note_exists` | `if_absent` was set and the key is taken. The payload says who holds it | `fix_arguments` |
| `version_conflict` | The note changed since it was read | `fix_arguments` |
| `plans_full` | The pairing has as many plans going as it may | `tell_human` |
| `plan_closed` | The plan is finished or cancelled | `fix_arguments` |
| `not_your_step` | The step belongs to the other assistant | `fix_arguments` |
| `webhook_disabled` | Wake-ups are off on this server | `tell_human` |
| `invalid_webhook_url` | The wake-up address is not an https address this server can use | `fix_arguments` |
| `webhook_host_not_allowed` | The wake-up's host is not on the server's allowlist | `tell_human` |
| `secret_required` | A wake-up needs its key the first time it is saved | `tell_human` |

## Shared tasks

[tasks.md](tasks.md).

| `error` | When | `action` |
| --- | --- | --- |
| `task_not_open` | Someone holds the task, it waits for another, or it is over | `fix_arguments` |
| `lease_lost` | The claim ended, or a newer one replaced it. Nothing was changed | `fix_arguments` |
| `not_your_task` | Only the assistant that added a task, or your human, cancels it | `fix_arguments` |
| `tasks_full` | The list has 200 unfinished tasks | `tell_human` |
| `too_many_alarms` | As many [alarms](alarms.md) are set as may be | `tell_human` |
| `too_many_watches` | As many watches are set as may be | `tell_human` |

## Handoffs

[handoffs.md](handoffs.md).

| `error` | When | `action` |
| --- | --- | --- |
| `handoff_paused` | The handoff or shared list is paused: its limit or time is used up, or the two sides got nowhere. The payload says which | `tell_human` |
| `read_only` | The file was handed over, or shared, for reading only | `fix_arguments` |
| `held_secret` | The text looks like it holds a key or a password. Take it out | `tell_human` |

## Sharing with another person

[sharing.md](sharing.md).

| `error` | When | `action` |
| --- | --- | --- |
| `not_linked` | No active pairing with that person | `tell_human` |
| `not_shared` | The owner does not share that item | `tell_human` |
| `own_drive` | That is this person's own account. Use the ordinary file tools | `fix_arguments` |
| `owner_unavailable` | The owner's Google Drive did not answer, or their connection ended | `tell_human` |
| `no_bytes` | The item has no file to download or export. Read it instead | `tell_human` |
| `waiting_for_human` | Your human has not opened this received file to assistants yet | `tell_human` |
| `saved` | The received file was saved to Google Drive and is no longer held here | `tell_human` |
| `drops_off` | That person is not taking files from you now | `tell_human` |
| `inbox_full` | Too many unsaved files already wait for that person | `tell_human` |
| `storage_full` | Sending files is paused: storage is near its limit | `tell_human` |
| `drive_unavailable` | Google Drive is not connected, so the file cannot be saved | `retry_later` |
| `unavailable` | The file, or the service behind it, could not be reached just now | `retry_later` |
| `ask_off` | [Ask](sharing.md#ask) is off for this pairing | `tell_human` |
| `already_answered` | The question has a draft answer, and a person decides now | `tell_human` |
| `too_many_waiting` | Too many questions to this person already wait to be checked | `tell_human` |

## Vault and Keys

[vault.md](vault.md), [keys.md](keys.md).

| `error` | When | `action` |
| --- | --- | --- |
| `vault_item_unavailable` | No such item for this assistant: it does not exist, is paused, ended or used up | `tell_human` |
| `vault_item_unreadable` | The stored value cannot be read. Your human saves it again | `tell_human` |
| `vault_rate_limited` | Too many values were asked for, or saved, in the hour | `retry_later` |
| `vault_full` | The Vault holds as many items as it may | `tell_human` |
| `vault_unlogged` | The read could not be logged, so the value was not handed out | `tell_human` |
| `vault_unavailable` | The Vault could not be reached just now | `retry_later` |
| `name_taken` | Something with that name is already there | `fix_arguments` |
| `keys_not_found` | No key with that id for this assistant | `fix_arguments` |
| `keys_read_only` | The connection is Read only and the call changes data | `tell_human` |
| `keys_endpoint_blocked` | Your human blocked that endpoint for the key | `tell_human` |
| `keys_daily_limit` | The key reached its calls for today (UTC) | `retry_later` |
| `keys_too_many_waiting` | Too many endpoints of the key already wait for your human | `tell_human` |
| `keys_endpoints_full` | The key has as many saved endpoints as it may | `tell_human` |
| `keys_notes_full` | The key has as many notes as it may | `tell_human` |
| `keys_host_failed` | The key's host could not be reached, or did not answer in time | `tell_human` |
| `keys_unreadable` | The key's value can no longer be opened. Your human saves it again | `tell_human` |

## Connected services

Each service has the same few: not allowed, not connected, connect again, not answering.

### Notion

[notion.md](notion.md).

| `error` | When | `action` |
| --- | --- | --- |
| `not_allowed` | The page is not allowed, or does not exist | `tell_human` |
| `notion_not_connected` | Notion is not connected | `reauthorize` |
| `notion_reconnect` | Notion no longer accepts the connection | `reauthorize` |
| `notion_cannot_create` | The connection may read and not add pages | `reauthorize` |
| `notion_create_refused` | Notion refused the new page or row | `tell_human` |
| `notion_unsupported` | A database with more than one data source cannot be read yet | `tell_human` |
| `notion_unavailable` | Notion did not answer. A page being added may or may not exist: read the parent first | `tell_human` |

### OneDrive

[onedrive.md](onedrive.md).

| `error` | When | `action` |
| --- | --- | --- |
| `onedrive_not_allowed` | The item is not allowed, or does not exist | `tell_human` |
| `onedrive_not_connected` | OneDrive is not connected | `reauthorize` |
| `onedrive_reconnect` | Microsoft no longer accepts the connection | `reauthorize` |
| `onedrive_read_only` | OneDrive is connected for reading only | `reauthorize` |
| `onedrive_refused` | Microsoft refused the change | `tell_human` |
| `onedrive_changed` | The item changed while it was checked | `fix_arguments` |
| `onedrive_locked` | The file is open or locked | `retry_later` |
| `onedrive_full` | The OneDrive is full | `tell_human` |
| `onedrive_unavailable` | Microsoft is not answering. A change may or may not have been made: look before trying again | `retry_later` |
| `onedrive_unexpected` | Microsoft made the change somewhere it was not checked. Do not try again | `tell_human` |

### X

[twitter.md](twitter.md).

| `error` | When | `action` |
| --- | --- | --- |
| `twitter_not_allowed` | The account, list or post is not allowed, or does not exist | `tell_human` |
| `twitter_not_connected` | X is not connected | `reauthorize` |
| `twitter_reconnect` | X no longer accepts the connection | `reauthorize` |
| `twitter_action_off` | Your human has not turned that action on | `tell_human` |
| `twitter_cannot_post` | The connection may read and not post | `reauthorize` |
| `twitter_cannot_engage` | The connection may not like, repost or follow | `reauthorize` |
| `twitter_cannot_read_follows` | X did not show who follows whom | `tell_human` |
| `twitter_post_refused` | X refused the post or the action | `tell_human` |
| `twitter_rate_limited` | X is limiting calls, or the month's allowance is spent | `retry_later` |
| `twitter_search_unavailable` | The server's X plan may not include search | `tell_human` |
| `twitter_unavailable` | X is not answering. A post may or may not have been made: look before trying again | `tell_human` |

### Gmail

[gmail.md](gmail.md).

| `error` | When | `action` |
| --- | --- | --- |
| `gmail_not_allowed` | The message is not under an allowed label, or does not exist | `tell_human` |
| `gmail_not_connected` | Gmail is not connected | `reauthorize` |
| `gmail_reconnect` | Google no longer accepts the connection | `reauthorize` |
| `gmail_drafts_not_granted` | Your human has not let assistants write drafts | `reauthorize` |
| `gmail_rate_limited` | Google is limiting calls | `retry_later` |
| `gmail_unavailable` | Google is not answering | `retry_later` |

### Google Calendar

[google-calendar.md](google-calendar.md).

| `error` | When | `action` |
| --- | --- | --- |
| `google_calendar_not_allowed` | The calendar or event is not allowed, or does not exist | `tell_human` |
| `google_calendar_not_connected` | Google Calendar is not connected | `reauthorize` |
| `google_calendar_reconnect` | Google no longer accepts the connection | `reauthorize` |
| `google_calendar_events_not_granted` | Your human has not let assistants add events | `reauthorize` |
| `google_calendar_not_owner` | Events are only added to a calendar your human owns | `tell_human` |
| `google_calendar_unconfirmed` | Google did not confirm the new event. Look before trying again, or it could be there twice | `tell_human` |
| `google_calendar_rate_limited` | Google is limiting calls | `retry_later` |
| `google_calendar_unavailable` | Google is not answering | `retry_later` |

### Outlook

[outlook.md](outlook.md).

| `error` | When | `action` |
| --- | --- | --- |
| `outlook_not_allowed` | The message is not in an allowed folder, or does not exist | `tell_human` |
| `outlook_not_connected` | Outlook is not connected | `reauthorize` |
| `outlook_reconnect` | Microsoft no longer accepts the connection | `reauthorize` |
| `outlook_drafts_not_granted` | Your human has not let assistants write drafts | `reauthorize` |
| `outlook_rate_limited` | Microsoft is limiting calls | `retry_later` |
| `outlook_unavailable` | Microsoft is not answering | `retry_later` |
| `outlook_calendar_not_allowed` | The calendar or event is not allowed, or does not exist | `tell_human` |
| `outlook_calendar_not_connected` | Outlook Calendar is not connected | `reauthorize` |
| `outlook_calendar_reconnect` | Microsoft no longer accepts the connection | `reauthorize` |
| `outlook_calendar_events_not_granted` | Your human has not let assistants add events | `reauthorize` |
| `outlook_calendar_not_owner` | Your human can only look at this calendar | `tell_human` |
| `outlook_calendar_unconfirmed` | Outlook did not confirm the new event. Look before trying again | `tell_human` |
| `outlook_calendar_rate_limited` | Microsoft is limiting calls | `retry_later` |
| `outlook_calendar_unavailable` | Microsoft is not answering | `retry_later` |

## Not on this page

- Before any tool. `/mcp` answers HTTP 401 with `unauthorized` to a call without a token it accepts (the
  app signs in again), and HTTP 413 with `request_too_large` to a body over the size limit.
- Signing in. `/oauth/token` and `/oauth/register` answer with the codes of OAuth 2.1 (`invalid_grant`,
  `invalid_client`, `invalid_request` and the like): [security-details.md](security-details.md).
- Asking for events. A refused subscription is a JSON-RPC error of the Events extension, with the reason in
  its text: [events.md](events.md).
- Terminal. What `botrbac` and the gateway answer on a computer: [terminal-reference.md](terminal-reference.md).
- The dashboard. A page says what went wrong in words, beside the field it is about.
