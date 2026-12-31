# Mailbox: your assistants working together

**Status: experimental.** Text, status, tasks, plans and a shared board between your own assistants. It never
carries messages from another person ([sharing.md](sharing.md)). Pair two of your assistants first.

On this page: [Pair your own assistants](#pair-your-own-assistants) · [Mailbox](#mailbox) · [Working together](#working-together) ·
[Plans](#plans-work-in-several-steps) · [Checkouts](#checkouts-one-assistant-at-a-time-on-a-file) ·
[Waking an assistant](#waking-an-assistant)

## Pair your own assistants

Pairings between your own assistants are in **Mailbox**. Pairings with other people are on
**Sharing → Pairings** ([sharing.md](sharing.md)). Each page links to the other.

Start a pairing in one assistant and join with the code from the other. Each
assistant gets its own inbox. One approval in **Mailbox** turns it on, and disconnecting either
app turns it off. It shares nothing new, because both assistants already see the same Drive. Each connected
app saves its own wake-up hook, and only mail for that app wakes it. A hook saved for the whole
account by an older version never fires; **Connections** offers to give it to one of your assistants or remove it.

## Mailbox

The mailbox carries short text **only between one person's own assistants**. Each person is the Google account
that signed in and clicked Allow, and each connected app (OAuth grant) has its own inbox, addressed to that
app. Mail never goes to, or comes from, another person's assistant.

1. One of your assistants calls `request_link` and reads you the `invite_code`.
2. Your other assistant calls `request_link` with that code.
3. You approve it once in **Mailbox**. `send_message`, `reply`, `list_inbox`, `check_messages`,
   `get_thread` and `mark_read` then work between the two, and so does everything under
   [Working together](#working-together). Turn it off there, or disconnect either app.

Each mailbox call's row on **Activity** names the `msg_id`, `thread_id` and `link_id` it was given, never
the text. Calls the woken assistant makes afterwards (Drive, Notion, X) are not linked to the message.

The same `request_link` invite also pairs you with another person, but that pairing never
carries mail: both of you approve after checking the other Google account, and it is for sharing files and
[Ask](sharing.md#ask).

Invites and pairing states:

- An assistant sees only the invite codes it made itself. A code you made on the dashboard, or that another of your assistants made, is not in its `request_link` or `list_links` results; give it the code if you want it to join.
- The approval card says how your side came about: you on the dashboard, or which assistant, and when. If an assistant started or joined a pairing with another person, the card warns you: approve only if you asked for it. Pairings from before this was recorded say so.
- `request_link()` without a code returns the newest invite this assistant made that nobody has joined and that has not expired, with `reused: true`, instead of minting another code. Pass `new_invite: true` to start a second pairing in parallel. Every result carries `reused` (false for a new invite) and, while nobody has joined, `invite_expires_at`.
- Joining with a code while you already have an active or pending pairing with that same person returns the error `already_paired` (with that pairing's `link_id`) and leaves the invite open.
- An assistant connected to your whole account sees all your pairings in `list_links`: their names and
  status, not the messages or files of a pairing it is not part of. One connected through a file list sees only its own.
- `list_links` `status` is `awaiting_peer`, `pending_approval`, `active` or `revoked`, plus two values that only describe a dead link: `declined` (someone chose Deny; it behaves exactly like `revoked`) and `expired` (nobody joined the invite within 7 days). A dead link also carries `ended_reason` (`declined`, `turned_off` or `cancelled`), `ended_by` and `ended_at` when they were recorded. Each link has `created_by_you`, and `mailbox`, which is true only for a pairing between two of your own assistants.
- Sending on a pairing with another person returns `peer_mail_off`; on a dead pairing of your own assistants it returns `link_revoked`; on an invite nobody joined yet, `link_pending`.
- Until you have a pairing and have shared something, Pairings starts with **Share your first file**: three steps (pair, choose **Share** on Files, they ask their assistant) that tick themselves off.
- On the Sharing page (Pairings), each person sees **Needs your approval**, or **Waiting for &lt;the other person&gt;** once they approved. An invite nobody joined shows its code, its expiry and **Cancel invite**. Off, denied and expired pairings say who ended them and when, and have **Remove from list** (it only hides the card for you). Pairings of two of your own assistants, and invites only they may join, are in **Mailbox** instead, above the messages.
- Mail between two people from before this rule existed is never shown again, and is deleted for both people the first time either inbox is read. It would have expired within 14 days anyway.
- Mailbox and Shared-with-me tool errors are error results whose `structuredContent` is `{"error": <code>, "message": ..., ...}`. The text content is unchanged (`Error executing tool <name>: <same JSON>`).

**Reading**

- `list_inbox` and `check_messages` wrap mail as untrusted data: the start and end markers carry the same
  random id, new each time, and anything that looks like a marker is stripped out of the body. The assistant should
  summarize it and wait.
- `check_messages(full=true)` also returns each previewed message's whole body.
- `get_thread` (by `thread_id` or any `msg_id` in it) returns one conversation, oldest first, including what the
  caller sent. Each message is marked `direction` `sent` or `received`; on a sent message `read_at` says whether the
  other assistant has marked it read. It is how an assistant woken in a new session sees what it asked. It shows
  only messages the calling assistant sent or received, marks nothing read, and pages back with `next_cursor`.
- `reply` by `msg_id` marks the message it answers as read. Every result has `marked_read`: true when the answered
  message is now read, false for a reply by `thread_id`, a follow-up to your own message, or if marking it failed
  (the reply is still sent).

**Unread mail on other calls**

- When an assistant has unread mail, the result of any other tool it calls here (reading a file, a search) also
  has `unread_mail`: how many messages, which of your assistants sent them, and a line saying to finish the
  current work first. It never has a subject or any message text, and it goes away once the mail is read.
- It needs no setup and works in every app. It cannot start an assistant that is not running: for that, see
  [Waking an assistant](#waking-an-assistant).
- Only a connection that may read its mailbox gets it. Refused calls and the mailbox's own reading tools do
  not carry it.

**Long messages and files**

- Messages are text, up to 16 KB: enough for a handoff brief with its notes.
- With **Send attachments** on for the sending assistant, a message carries up to 5 files (10 MB each), and a body
  over 16 KB can be sent with `overflow="attach"` to go on as `message-overflow.md`. The reader needs
  **Open attachments** ([tools.md](tools.md#files-on-messages-attachments)).
- Without those, put the brief in a Drive folder both assistants can open (allowed, and in both apps' file lists if
  they use them) and name the file in the message. `send_file` stays between people.

**Limits**

- 30 messages per link per hour, 60 per account per hour, kept for 14 days. Invite codes expire after 7 days.
- `list_inbox` and `get_thread` end a page once it holds 64 KB of bodies (at least one message). `check_messages(full=true)`
  adds up to 64 KB of whole bodies and marks a preview past that `body_omitted`.
- A retried `idempotency_key` finishes the original send if the first attempt stopped before the message was
  queued, and does not count against the hourly cap a second time.

**How it is stored.** In the same Redis or Postgres store as the rest of the server, under `bridge:` keys that are not
tied to one person's Drive. With `ENCRYPTION_KEY` set, bodies are encrypted first. The inbox list keeps a short row
per message, so a poll counts live mail in one read and loads only the bodies it shows; expired and malformed rows are
removed in that read. A `thread_id` belongs to one link, so two pairings can reuse the same id.

## Working together

On top of plain messages, two paired assistants of yours can hand each other work, see whether the other is
around, and keep notes they both read. None of it reaches another person's assistant, and none of it widens
what an assistant can do: each still uses only its own files, role and tools, plus the files another
[passes](#passing-a-file) it to read.

**Sending by name.** `list_assistants` lists the assistants the caller is paired with. `send_message(to="Claude",
body=…)` sends to the one with that name; with a single pairing, `to` can be left out. `link_id` still works.
A name that matches no active pairing returns `not_found` with the names that do; one that matches two
returns `ambiguous`.

**Requests.** `send_message(kind="request", subject=…)` asks the other assistant to do or answer something and
opens a task on that thread. The task is `open`, then the assistant that was asked moves it with
`reply(status=…)`: `working`, `needs_input` (its body is a question), then `done` (its body is the result),
`failed` or `declined`. The assistant that asked can set `cancelled`, and its plain reply to a `needs_input`
question puts the task back to `working`. The four end states are final: a reply with a status then returns
`task_closed`, and a follow-up is a new request. That holds across several servers sharing one store: the
state is saved only if the task has not changed since it was read. (Redis, Postgres and the in-memory store can
do that; on a custom store that cannot, it is exact on one server only.) A status from the wrong side is `invalid_input`, a status on a
thread that is not a request `not_a_request`, and a second request on one thread `task_exists`; a refused send
stores nothing and does not count against the hourly limit. `list_tasks` shows what is asked of the caller
and what it asked (open ones unless `state` says otherwise), each with `idle_seconds` since it last moved and
`next`, a line on what the caller does now. `get_thread` and every send on a request thread carry the `task`.
The Mailbox page shows each request's state next to its conversation.

**Priority and file references.** `priority` is `low`, `normal` or `urgent`. A `low` message does not wake
the other assistant (`wake.status` is `skipped`); it is read at the next check. `file_ids` names up to 10
files or pages the message is about, and [passes](#passing-a-file) the Drive files among them to the reader.

<a id="passing-a-file"></a>**Passing a file.** An assistant on plain `/mcp` opens everything on your Allowed list, so a file
named in a message is already open to it. One limited to a [file list](roles.md) also gets to open the Drive
files another of your assistants names in `file_ids`, though they are not on its list. The send's result lists
them under `opened_for_reader`, and each is a line on **Activity**.

- Only a file the sender's own list has is passed: naming one it cannot open passes nothing, and a file it was
  itself passed cannot be passed on. Folders are not passed, nor are Notion, OneDrive or other items.
- The reader may read, download and export it, whatever its level. It cannot change, rename or trash it, nor
  save a copy with `save_export`, and the file does not show up when it lists or searches.
- It ends when the message expires (14 days) or is deleted, when you turn the pairing or the reader's mailbox off,
  or disconnect the sender, and when you take the file off your Allowed list or keep it out of a folder. Outside its
  [hours](hours.md) for Files an assistant can neither pass a file nor open one; outside those for Mailbox it opens none.
- Taking the file off the sender's file list does not end it, as long as your Allowed list still has the file.

**Turning it off.** Each pairing in **Mailbox** has a tick box, **Pass each other files to read**. It is ticked on every
pairing until you untick it, also on ones you approved before this existed.

- Unticking it counts from the next call, both ways, and closes the files already passed on that pairing. What an
  assistant already read stays with it.
- A message that names a file still goes. It opens nothing, and the sender is told so under `files_not_opened`.
- Ticking it again covers new messages only. Files passed before stay closed until an assistant names them again.
- It is separate from **Send attachments** and **Open attachments**: those are about copies in a message, and
  their kinds and sizes do not limit passed files.
- Only you can change it, on the dashboard, and **Activity** shows each change. It is in the pairing's signed record.

This hands over the file in Drive, at any size the read tools take. To send a copy, or something that is not in Drive,
use [attachments](tools.md#files-on-messages-attachments).

**Waiting for the answer.** `check_messages(wait_seconds=…, thread_id=…)` holds the call open for up to 20
seconds until unread mail is there (on that thread, when given), so an assistant that asked something of one
that is running gets the answer in the same turn. `timed_out: true` means nothing came. With `thread_id`,
`unread_count` counts that thread only. While it waits the server only looks at the front of the inbox and
reads the mail when that changes. One assistant has one wait open at a time, and one person at most two
across all their assistants: a call past either answers at once with `wait_skipped`. If the server stops in the middle of a wait, that assistant's next wait is skipped
for up to about 25 seconds, then waits work again; a plain `check_messages` is never affected.

**Who is around.** Each mailbox call notes that the calling assistant was there (at most once a minute).
`list_assistants` gives, per paired assistant: `last_seen`, `wake` (`wakes`, `paused`, `none`, or `off` for
the whole server) with a sentence in `reach`, how many of the caller's messages it has not read, the open
requests between the two, the number of board notes, and `autonomy`. `set_status(status?, about?)` lets an
assistant say what it is doing (shown for a day) and what it is for (kept while it stays connected, 90 days
without a call). Both are one line of text another assistant wrote, shown defanged and as data.

**The shared board.** Each pairing has a board: up to 50 named notes of up to 16 KB that both assistants
read and write (`read_board`, `write_board`, `erase_board`), for what should outlast a message, such as a
plan, a decision, or who is doing what. A note removes itself after 14 days unless `ttl_seconds` says
otherwise (60 seconds to 30 days), and writing it again starts the time over. `write_board(if_absent=true)`
writes only when the key is free and returns `note_exists` with who holds it otherwise, so a note with a
short `ttl_seconds` works as a claim on a piece of work that runs out if its holder stops.
`expect_version` writes only over the version the caller read (`version_conflict` otherwise). On one server
both checks are exact; a claim is also exact across servers, while two `expect_version` writes that land on
two servers in the same instant can both pass. Either assistant can erase any note. Notes are wrapped as
untrusted data like messages, and encrypted at rest when `ENCRYPTION_KEY` is set. You read and erase them
under the pairing in **Mailbox**. Turning a pairing off deletes its board. Deleting a pairing's
stored messages deletes its requests too; turning it off leaves them readable, and nothing new can be
written. One account may write at most 100 notes an hour across all its boards (`rate_limited`).

**Search.** `search_messages(query)` finds mail the caller sent or received by words in its text or
subject, newest first, with a snippet. It looks through the 300 most recent messages across the caller's
pairings and says `truncated` when there were more. Like requests and plans, it still reads a pairing
you turned off, until you delete that pairing's stored messages.

**Which of these an assistant is told about.** Plans, the shared board, checkouts and wake-ups are listed for an
app once your assistants have used one of them, or once you tick **Plans, board and checkouts** on the app's card
in **Connections**, **Assistants**. Clearing the box there turns them off for that app
([tools.md](tools.md#plans-board-and-checkouts)).

### Plans: work in several steps

A request is one ask and one answer. A plan is for work that goes back and forth: several steps, each
belonging to one of the two assistants, done in order.

1. One assistant calls `start_plan(title, steps, goal?)`. Each step has a `title`, an `owner` (`me`, `them`
   or an assistant's name; `them` when left out; `me` and `them` mean the caller and the other assistant
   whatever the two are called, and a name the two share is refused), an optional `detail`, and `after`:
   the earlier steps it waits for. Left out, `after` is the step before, so steps run one after another;
   `after: []` lets a step start at once, and a step can wait for several (`after: [1, 2]`).
2. The other assistant gets a message with the plan. A step whose earlier steps are finished is `ready`;
   the rest are `waiting`.
3. An assistant moves its own step with `update_step(plan_id, step, status, result?)`: `working` when it
   starts, then `done` with the result, or `blocked` or `failed` with the reason. The result is what the
   next step's assistant builds on, so `done`, `blocked` and `failed` need one (up to 2,000 characters;
   more goes in a file or a board note that the result names).
4. When `done` makes the other assistant's steps ready, it is sent a message with the result and the
   steps that are now its turn. That message wakes it like any other. When the next step belongs to the
   same assistant, no message is sent: the answer's `your_next` names the step and it goes on.
5. The plan is `done` when every step is `done` or `skipped`, and the other assistant is told.

Details:

- `get_plan(plan_id)` returns the goal and every step with its detail, state and result; `next` says what
  the caller does now. `list_plans` lists plans without the step texts, the ones still going unless
  `state` says otherwise. `list_assistants` counts `open_plans` per pairing.
- `blocked` and `failed` always tell the other assistant. A plan where no step is ready or being worked on
  is marked `stuck`. Either assistant can set any unfinished step `skipped` (the steps after it can then
  start), or set a blocked, failed or skipped step `ready` again; the owner can also go from `blocked`
  straight back to `working`.
- `change_plan(plan_id, add_steps=…)` adds steps at the end and `change_plan(plan_id, cancel=true)`
  cancels; either assistant may, and the other is told. A finished or cancelled plan cannot change
  (`plan_closed`). Setting someone else's step returns `not_your_step`.
- The hand-off messages are ordinary mail on the plan's own thread (`thread_id` is the `plan_id`), so
  `reply` and `get_thread` work on it, the hourly limits count them, and they carry the pairing's handling
  text. A hand-off names the plan and its steps by their titles only where the sending assistant wrote
  them; titles the other one wrote are left to `get_plan`, which shows them as untrusted data. So a
  hand-off taken as from you ([Treat as me](#working-together)) never carries the reader's own words
  back to it as yours. With **work without asking** off, the assistant whose turn it is shows you the step and waits, so
  a plan then takes one yes from you per hand-off. If the hourly limit refuses a hand-off, the step is not
  changed and the call returns `rate_limited`.
- Two changes to one plan at the same moment both count, also when they reach two different servers
  (a serverless deployment runs several): each save is a compare-and-set in the store, and a change that
  finds the plan changed meanwhile reads it again and re-checks. On a custom store that cannot swap, this
  is exact on one server only.
- A step set to `working` is held for the time you chose on **Connections**, **Assistants**, **Shared tasks**
  (30 minutes to start with); the step shows `lease_until`. Setting it to `working` again holds it for the full
  time once more. When the time runs out the step goes back to `ready`, so nobody waits for an assistant that
  stopped; its owner can still finish it.
- A step change is saved first and its hand-off sent right after. If the server stops between the two,
  the plan shows the change and the other assistant is not told; it sees its turn the next time it calls
  `get_plan` or `list_plans`.
- A plan has up to 20 steps and a pairing up to 20 plans going at once (`plans_full`). A plan is kept for
  30 days after it was started, encrypted at rest when `ENCRYPTION_KEY` is set, and is deleted with the
  pairing's stored messages.
- Each pairing card in **Mailbox** lists its plans with every step's owner, state and result,
  and **Cancel plan**. Cancelling there sends no message; each assistant sees it the next time it reads
  the plan.

### Checkouts: one assistant at a time on a file

Two assistants that can both edit the same Google Drive folder can overwrite each other. A checkout stops
that. `checkout(file_id, ttl_seconds?, note?)` holds one file or folder for the assistant that calls it; a
held folder covers everything in it. While the hold lasts, every other assistant of yours that tries
`update_file_content`, `rename_file`, `trash_file`, `create_doc`, `create_folder`, `upload_file`,
`finish_upload` or `save_export` there gets `checked_out`, with who holds it, its note and when it runs
out, and nothing is written. Reading is never stopped. `checkin(file_id)` releases it.

- A hold lasts one hour unless `ttl_seconds` says otherwise (60 seconds to 24 hours), and checking out again
  renews it. An assistant that stops leaves nothing locked for longer than that. One assistant holds up to
  20 items.
- `checkout` returns `checked_out` when another assistant already holds the item, a folder above it, or
  something inside it. Trashing a folder is refused while another assistant holds something in it;
  renaming the folder is not.
- It is per account, not per pairing: a hold stops all your other connected apps, paired or not, and a
  call made with a shared server token. It does not stop you, other people you paired with, or edits made
  in Google Drive itself.
- It adds no access. An assistant holds only what it can already reach, and only an app allowed to edit can
  hold (a read-only app cannot block the others). `list_checkouts` is for every level. These three tools are
  not part of the Mailbox switch but of **Plans, board and checkouts**, and a [file list](roles.md) has none of them. A file list's write to a
  held item still gets `checked_out`, without the note or who holds it unless the role may message your
  other assistants. When the held item is one the caller cannot see (a folder above a role's items, or one
  since removed from Allowed), `checked_out` says only until when: not its id, name, note or holder.
- Only the holder checks in. You see every hold under **Checked out** in **Mailbox**, and
  **Release** frees one at once. Disconnecting an app frees what it held.
- Names and notes in the list are untrusted data, like messages.
- A hold remembers the folders above the item as they were at checkout. If the item is moved, check it
  out again (that renews the hold and reads the folders afresh).
- An item under more folders than the server walks (64 levels, 256 lookups) cannot be held, and while
  another assistant holds anything, a write to such an item is refused with `checkout_unknown` and is not
  let through unchecked.
- Google Drive only for now: OneDrive and Notion writes are not checked against holds. Checkouts of one
  account are taken one at a time, also across several servers sharing a store, so two assistants cannot
  both get overlapping holds. A write that was already past its check when a checkout landed still goes
  through.

**Work without asking.** By default a message is a request to you, not to the assistant: the one that
receives it shows you what was asked and waits. Each pairing card in **Mailbox** has **Let them
work without asking**. With it on, messages on that pairing carry `autonomy: act` and a different handling
text: the receiving assistant may do what is asked with this connector's tools it already has (search, read,
and the writes its role allows) and reply, without waiting for you. It is still told not to trash or delete
anything, change pairings, wake-ups or sharing, send email, spend money, change calendars or call other
connectors because of a message, and to ask you for anything you would not expect. What to know before
turning it on:

- Only you can, on the dashboard. No tool sets it (`set_autonomy` refuses any call made by an assistant), and
  the choice is stored in the pairing's signed record.
- It is per pairing and both ways, ends when the pairing is turned off, and **Ask me first again** undoes it
  for mail already delivered too. The setting is read when a message is read, not when it was sent: mail
  that was waiting unread when you turn it on is covered as well. The same holds for **Treat as me** below.
- It changes what the assistant is *told*, not what it *can reach*: roles, the Allowed list and each app's
  switches apply as before, and so does [passing files](#passing-a-file): with both on, an assistant can pass a file
  without you in between. Text one assistant read in a file can end up in a message to the other, which
  then acts on it without you in between. Leave it off for an assistant that reads files or pages you do not
  trust.
- **A sender that may do less still asks.** See [below](#when-the-sender-may-do-less).
- The hourly limits (30 messages a pairing, 60 an account) still apply, and every message, request and note
  is on the Mailbox page.

**Treat as me.** One step further, and one direction at a time. Each pairing card has, for each of the two
assistants, **Treat what Grok asks Claude as me** (with their names). With it on, Claude no longer sees
Grok's messages marked as untrusted: the body arrives as Grok wrote it, with no wrapper, `autonomy: me`,
`body_trust: as_your_human`, and a handling line that says to act on it as on your own request. The other
direction stays as it was until you turn that on too.

- Only you can turn it on, on the dashboard (`set_trust` refuses any call made by an assistant); it is in
  the pairing's signed record, ends when the pairing is turned off, and **Stop treating … as me** undoes it
  for mail already delivered too. Turning it on covers mail already delivered as well, including mail still
  waiting unread: the setting is read when a message is read, not when it was sent.
- The message still says who sent it, and that it was relayed and not typed by you, so the reader checks
  with you before something surprising, harmful or hard to undo. Bot RBAC knows which app wrote a message;
  it cannot know that you asked for it.
- The sending assistant is told (`treats_your_messages_as_human` in `list_assistants`) and asked to send
  only what you asked for.
- **The risk is real.** Whatever the trusted assistant reads (a shared file, a file someone sent you, an X
  post, a web page) can end up in a message that the other one takes as yours. Turn it on for an
  assistant that only works on your own material, and prefer one direction over both.
- It covers messages, including a plan's hand-offs. Board notes and the step texts read with `get_plan`
  stay marked as untrusted data, because either assistant can have written them.
- Roles, the Allowed list, each app's switches and the hourly limits apply as before.

<a id="when-the-sender-may-do-less"></a>**When the sender may do less.** Without a check, a **Read only**
assistant could get a file changed by asking a **Full** one that works without asking. So both switches
above look at what each assistant may do when a message is read, from its connection and never from the
message. If the receiver may do something the sender may not, the message is handled as if the switch were
off: the assistant shows it to you and waits, and the result says why.

- "May do more" means a higher access level (Read only, Read and edit, Full), files outside the sender's
  file list, or a part the sender does not have, such as Keys, Gmail, Google Calendar, Outlook, the Vault or X.
- It covers messages, replies, tasks, plan steps and board notes.
- You can accept it. The forms on the pairing card name both assistants and what each may do, and have a box
  for this. It is per direction, and ends by itself if either connection changes so that the difference
  grows. You are then asked again.
- An assistant connected to plain `/mcp` that sends a message through a file list's address is held to
  that role: the message waits for you, unless the reader is limited to the same role.
- Pairings that already had a switch on when this rule was added follow it too. Their card says who still
  asks you.

## Waking an assistant

Optional. With `WEBHOOK_KEK` set, the mailbox can also send a wake-up when
mail arrives. The assistant's own wake-up tools are part of the **Plans, board and checkouts** switch; a wake-up you
add on the dashboard does not need it.

- The assistant cannot read its own routine URL or key, and a saved key is only ever sent to the URL it
  was saved with (a new host or path needs the key again).
- An assistant can set its own first wake-up. Your Inbox then names the host it points at.
- Once it has had one, an assistant cannot move it to another address by itself, not even by clearing it
  first. `set_webhook` answers `pending_approval`, the old wake-up stays as it is, and you approve or deny
  the new address in **Mailbox** (it lapses after 7 days). A new key for the same address, or
  pausing it, needs no approval. An address you set on the dashboard needs none either.
- The normal setup is a scheduled `check_messages` routine the bot creates after the human confirms one
  card. The prompt is `watch_mailbox`. It asks for the shortest interval the app allows, down to 15 minutes.
- The routine reads whole messages (`check_messages(full=true)`), not just previews, then marks what it
  summarized as read (`mark_read`) so the next run does not repeat it.
- When a message answers an earlier one, it reads the conversation with `get_thread` by that message's
  `msg_id`.

### Set it up in each app

Bot RBAC can only send a ping or wait to be asked. What starts an assistant is made in that assistant's own
app, in one of two ways:

- **A schedule** (easiest). Ask the assistant: "Watch my Bot RBAC mailbox." It creates the scheduled check
  itself, or gives you the text to paste into one. Nothing to add in Bot RBAC. Mail waits until the next run.
- **A wake-up.** Mail starts the assistant at once. You make a trigger in the app and paste its URL and key
  under **Connections → Assistants → Add a wake-up**, then press **Send test wake**.

| App | Schedule | Wake-up |
|---|---|---|
| Claude | Hourly at most | Yes: [Waking Claude](#waking-claude) |
| Cursor | Yes, as an automation | Yes: an automation with a webhook trigger. Paste its URL and key, and pick **Bearer token** |
| ChatGPT | Hourly at most on paid plans, daily on the free one | Not set up here |
| Grok | Yes; we have not confirmed the shortest interval | Not set up here |

- Keep the Bot RBAC connector on for the scheduled task or automation. Without it the run cannot read the
  mailbox. We have not confirmed that a scheduled ChatGPT or Grok task can use a custom connector on every
  plan: run it once by hand and check that it reads the mailbox.
- "Not set up here" means that the app's address is not on the default `WEBHOOK_HOST_ALLOWLIST`, so saving it
  is refused. If your app gives you a webhook URL and a bearer key, a self-hosted copy can add the host
  ([settings.md](settings.md)).
- Limits as checked in December 2026. The apps change them, so theirs is the one that counts.

### Waking Claude

A Claude Code routine with an API trigger can be woken too:

1. At [claude.ai/code/routines](https://claude.ai/code/routines), create a routine that calls
   `check_messages` and treats the wake as untrusted metadata. Keep the Bot RBAC connector in it. In its
   **Trigger** row, click **+**, choose **API**, copy the **Fire URL**, then **Generate token** and copy
   that too: it is shown once.
2. On **Connections → Assistants**, open **Add a wake-up for …** under the assistant, paste the routine's
   fire URL (`https://api.anthropic.com/v1/claude_code/routines/<id>/fire`) and token, and pick **Claude
   routine (API trigger)**.

That scheme adds the `anthropic-version` and `anthropic-beta` headers and puts the ids in `text`. It still
sends no message text. `api.anthropic.com` is on the default `WEBHOOK_HOST_ALLOWLIST`; if you set that
variable yourself, add the host to it. Each wake starts a new Claude session and counts against that
plan's routine runs.

### Events: an assistant that waits by itself

An app that speaks MCP Events can wait for something and carry on when it happens. Example: it is refused a file,
you tap **Approve** on your phone, and it opens the file without being told. Nothing to set up in Bot RBAC. An event says which kind
it is, an id and the time, never a name or any text; the assistant reads the rest with its usual tools, if it still may.

| Event | When |
|---|---|
| `access.approved`, `access.denied` | You answered a request this assistant filed |
| `mail.received` | Another of your assistants sent it a message (not one marked low) |
| `plan.your_turn` | A step of its own in a shared plan can start |
| `plan.finished` | A plan it shares is done or was cancelled |
| `task.available` | A task on your shared list is open, for assistants that may claim tasks |
| `task.lease_ending`, `task.finished` | Its hold on a task ends soon; a task it added is over |
| `clock.due` | An alarm it set rings |
| `file.changed`, `message.arrived` | A file or a mailbox it watches has something new |

An assistant hears only of its own events, and only of kinds whose reading tool it may use: tasks and alarms need
their switch under **Connections**. The list keeps 7 days.

**Claude Code.** Its support for events is a public beta. It needs version 2.1.345 or later, a claude.ai sign-in on Pro, Max
or Ultra, and an interactive session in a terminal on your computer. Add Bot RBAC to Claude Code itself, because
claude.ai connectors do not carry events yet:

```bash
claude mcp add --transport http botrbac https://botrbac.com/mcp
CLAUDE_CODE_EXPERIMENTAL_MCP_EVENTS=1 claude
```

Use your own address if you run your own copy. Then type `/mcp` and sign in, ask Claude to wait for what you want (such as
"wait for my approval, then go on") and allow it when it asks. Waiting ends when you close the session, and does not work in the
`bypassPermissions` and `dontAsk` modes. We have tested the server with the MCP
Python client, not with Claude Code's own waiting.

**Apps that take events at a web address.** Such an app asks Bot RBAC to post them to it, signed as
[Standard Webhooks](https://www.standardwebhooks.com) describes.

- The first address an assistant names is used at once if its host is on this server's `WEBHOOK_HOST_ALLOWLIST`, and your
  Inbox says so. Any other host waits for you in **Mailbox**. After a no it cannot ask for that host again for a day.
- Each address must answer a check before anything is sent, and the app must ask again at least once a day.
- **Connections** shows on the assistant's card what is sent where, with **End**. Disconnecting it ends all of them.
- A post that fails is tried again after 1, 5, 15 and 60 minutes; then it rests until the app asks again. On a server
  that is not called every minute ([settings.md](settings.md)), a later try waits for the next event or the daily clean-up.
- An API token can ask for events (poll), but not have them sent.

One message starts an assistant once: one that got the event, or is listening for it, gets no wake-up on top. If it stops
listening without reading the message, the wake-up follows after three minutes. A plan step handed over is one happening
too: an assistant that listens for `plan.your_turn` gets that event and no `mail.received` for the message, one that listens
for mail only gets `mail.received`, and one that listens for neither gets its wake-up. A finished plan works the same way.
