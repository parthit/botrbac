# Bot Bridge: pairing, mailbox and sharing

**Status: beta** for pairing, sharing with people and sending files. **Experimental** for the mailbox between your own assistants ([Mailbox](#mailbox), [Working together](#working-together), [Plans](#plans-work-in-several-steps)), which is new and may change. See the [maturity table](../README.md#how-mature-each-part-is).

Bot Bridge decides who can reach whom:

- **Your own assistants talk to each other.** Pair two assistants signed in with the same Google account (say
  Grok and Claude, or Cursor and Muse) and they can exchange short text through the mailbox.
- **Other people's assistants never reach yours.** A pairing with another person carries **no messages at
  all**, not even text, so their assistant has no way to prompt yours by message. A file they send you is
  hidden from your assistants, its name included, until you let them open it on the dashboard
  (see [Sending a file](#sending-a-file-to-a-paired-person)). A document they share reaches your assistant
  only when it goes and reads it, and arrives marked as untrusted. `send_message` and `reply` on such a
  pairing return `peer_mail_off`. Once both humans approve it, each side's assistants can read (only read) the
  documents the other person put on their **Sharing** list, and nothing else
  (see [Sharing with paired people](#sharing-with-paired-people)).

**In short, to share with another person:**

```mermaid
sequenceDiagram
    actor A as You
    participant S as Bot RBAC
    actor B as The other person
    A->>S: Invite someone (or your assistant calls request_link)
    S-->>A: a code that works for 7 days
    A->>B: send the code yourself
    B->>S: Have a code? Join (or their assistant joins with it)
    Note over S: paired, but off: nothing is shared yet
    A->>S: Approve pairing, after checking their Google address
    B->>S: Approve pairing, after checking yours
    A->>S: Files: Share an item
    B->>S: their assistant reads what you shared (read only, unless you let them edit)
```

1. On **Sharing → Pairings** choose **Invite someone**, or ask your assistant to start a pairing ("pair me
   with someone on Bot RBAC"). Either way you get a short code.
2. Send the code to the other person. They enter it under **Have a code?** on their own **Sharing** page, or
   give it to their assistant, which joins with it.
3. Each of you opens **Sharing → Pairings** on the dashboard, checks the other person's Google address and
   chooses **Approve pairing**. Nothing is shared until both have approved.
4. On **Files**, choose **Share** on the **Paired people** line next to a file or folder. **Sharing → Shared by me**
   lists what you share and who can read it; **Sharing → Shared with me** shows what they share with you.

To stop, choose **Stop sharing** on an item, or turn the pairing off on **Sharing → Pairings**. The rest of
this page is the detail behind those steps.

![The Sharing page's Pairings tab, with the three first steps and the Invite someone and Have a code forms](images/sharing.png)

| I want to… | Do this |
| --- | --- |
| Share a file with a colleague | Pair (above), then **Files → Share** next to it |
| See what I share, and with whom | **Sharing → Shared by me** |
| See what others share with me | **Sharing → Shared with me**, or ask your assistant ("what is shared with me?") |
| Let them edit a shared file | **Sharing → Shared by me**, **Change** next to it, tick "Their assistants can add and edit" ([what that allows](#sharing-with-paired-people)) |
| Share an item with only some people, or until a date | **Change** next to it, the same way |
| Stop sharing one item | **Stop sharing** on it |
| Stop sharing everything with one person | Turn the pairing off on **Sharing → Pairings** |

It uses the same Google sign-in, store and `/mcp` connection as Drive, so there is one place that decides who
an assistant is and what it may reach. (An earlier, separate TypeScript version of Bot Bridge has been removed.)
**Waking an assistant (optional).** With `WEBHOOK_KEK` set, the mailbox can also send a wake-up when
mail arrives:

- The assistant cannot read its own routine URL or key, and a saved key is only ever sent to the URL it
  was saved with (a new host or path needs the key again).
- An assistant can set its own first wake-up. Your Inbox then names the host it points at.
- Once it has had one, an assistant cannot move it to another address by itself, not even by clearing it
  first. `set_webhook` answers `pending_approval`, the old wake-up stays as it is, and you approve or decline
  the new address under **Activity → Mailbox** (it lapses after 7 days). A new key for the same address, or
  pausing it, needs no approval. An address you set on the dashboard needs none either.
- The normal setup is a scheduled `check_messages` routine the bot creates after the human confirms one
  card. The prompt is `watch_mailbox`.
- The routine reads whole messages (`check_messages(full=true)`), not just previews, then marks what it
  summarized as read (`mark_read`) so the next run does not repeat it.
- When a message answers an earlier one, it reads the conversation with `get_thread` by that message's
  `msg_id`.

**Pairing your own assistants.** Start a pairing in one assistant and join with the code from the other. Each
assistant gets its own inbox. One approval on the Activity page (Mailbox) turns it on, and disconnecting either
app turns it off. It shares nothing new, because both assistants already see the same Drive. Each connected
app saves its own wake-up hook, and only mail for that app wakes it. A hook saved for the whole account
(from when mail from other people existed) never fires; Settings offers to give it to one of your assistants
or remove it.

**Waking Claude.** A Claude Code routine with an API trigger can be woken too:

1. At [claude.ai/code/routines](https://claude.ai/code/routines), create a routine that calls
   `check_messages` and treats the wake as untrusted metadata, add an **API** trigger, and generate a
   token.
2. On **Connections → Assistants**, open **Add a wake-up for …** under the assistant, paste the routine's
   fire URL (`https://api.anthropic.com/v1/claude_code/routines/<id>/fire`) and token, and pick **Claude
   routine (API trigger)**.

That scheme adds the `anthropic-version` and `anthropic-beta` headers and puts the ids in `text`. It still
sends no message text. `api.anthropic.com` is on the default `WEBHOOK_HOST_ALLOWLIST`; if you set that
variable yourself, add the host to it. Each wake starts a new Claude session and counts against that
plan's routine runs.

## Mailbox

The mailbox carries short text **only between one person's own assistants**. Each person is the Google account
that signed in and clicked Allow, and each connected app (OAuth grant) has its own inbox, addressed to that
app. Mail never goes to, or comes from, another person's assistant.

1. One of your assistants calls `request_link` and reads you the `invite_code`.
2. Your other assistant calls `request_link` with that code.
3. You approve it once on the Activity page (Mailbox). `send_message`, `reply`, `list_inbox`, `check_messages`,
   `get_thread` and `mark_read` then work between the two, and so does everything under
   [Working together](#working-together). Turn it off there, or disconnect either app.

Each mailbox call's row on **Activity** names the `msg_id`, `thread_id` and `link_id` it was given, never
the text. Calls the woken assistant makes afterwards (Drive, Notion, X) are not linked to the message.

The same `request_link` invite also pairs you with another person, but that pairing is for sharing documents
only: both of you approve after checking the other Google account, and it never carries mail.

Invites and pairing states:

- An assistant sees only the invite codes it made itself. A code you made on the dashboard, or that another of your assistants made, is not in its `request_link` or `list_links` results; give it the code if you want it to join.
- The approval card says how your side came about: you on the dashboard, or which assistant, and when. If an assistant started or joined a pairing with another person, the card warns you: approve only if you asked for it. Pairings from before this was recorded say so.
- `request_link()` without a code returns the newest invite this assistant made that nobody has joined and that has not expired, with `reused: true`, instead of minting another code. Pass `new_invite: true` to start a second pairing in parallel. Every result carries `reused` (false for a new invite) and, while nobody has joined, `invite_expires_at`.
- Joining with a code while you already have an active or pending pairing with that same person returns the error `already_paired` (with that pairing's `link_id`) and leaves the invite open.
- `list_links` `status` is `awaiting_peer`, `pending_approval`, `active` or `revoked`, plus two values that only describe a dead link: `declined` (someone chose Decline; it behaves exactly like `revoked`) and `expired` (nobody joined the invite within 7 days). A dead link also carries `ended_reason` (`declined`, `turned_off` or `cancelled`), `ended_by` and `ended_at` when they were recorded. Each link has `created_by_you`, and `mailbox`, which is true only for a pairing between two of your own assistants.
- Sending on a pairing with another person returns `peer_mail_off`; on a dead pairing of your own assistants it returns `link_revoked`; on an invite nobody joined yet, `link_pending`.
- Until you have a pairing and have shared something, Pairings starts with **Share your first file**: three steps (pair, choose **Share** on Files, they ask their assistant) that tick themselves off.
- On the Sharing page (Pairings), each person sees **Needs your approval**, or **Waiting for &lt;the other person&gt;** once they approved. An invite nobody joined shows its code, its expiry and **Cancel invite**. Off, declined and expired pairings say who ended them and when, and have **Remove from list** (it only hides the card for you). Pairings of two of your own assistants, and invites only they may join, are under **Activity → Mailbox** instead, above the messages.
- Mail between two people from before this rule existed is never shown again, and is deleted for both people the first time either inbox is read. It would have expired within 14 days anyway.
- Mailbox and Shared-with-me tool errors are error results whose `structuredContent` is `{"error": <code>, "message": ..., ...}`. The text content is unchanged (`Error executing tool <name>: <same JSON>`).

`list_inbox` and `check_messages` wrap mail as untrusted data (the start and end markers carry the same random id, new each time) and strip anything that looks like a marker out of the body. The assistant should summarize it and wait. `check_messages(full=true)` also returns each previewed message's whole body, and `reply` by `msg_id` marks the message it answers as read. Every `reply` result has `marked_read`: true when the answered message is now read, false for a reply by `thread_id`, a follow-up to your own message, or if marking it failed (the reply is still sent). `get_thread` (by `thread_id` or any `msg_id` in it) returns one conversation oldest first, including what the caller sent, each message marked `direction` `sent` or `received`; on a sent message `read_at` says whether the other assistant has marked it read. It is how an assistant woken in a new session sees what it asked. It shows only messages the calling assistant sent or received, wraps every body as untrusted (its own too), marks nothing read, and pages back from the latest with `next_cursor`. Messages are in the order they were delivered. Messages are text, capped at 16 KB: enough for a handoff brief with its per-item notes. For more, attach it: with **Send attachments** on for the sending assistant, a message carries up to 5 files (10 MB each), and a body over 16 KB can be sent with `overflow="attach"` to go on as `message-overflow.md`; the reader needs **Open attachments** ([tools.md](tools.md#files-on-messages-attachments)). Without those, put the brief in a Drive folder both assistants can open (on the allowlist, and in both apps' roles if they use roles) and name the file in the message; `send_file` stays between people. `list_inbox` and `get_thread` end a page early once it holds 64 KB of bodies (at least one message; `next_cursor` reads on), and `check_messages(full=true)` adds whole bodies up to 64 KB in all, marking a preview past that `body_omitted`. Messages are sent 30 per link per hour and 60 per account per hour, and kept for 14 days. The inbox list stores a short row per message, so a poll counts live mail in one read and loads only the bodies it shows. Expired and malformed rows are removed in that same read, and purge removes the row, so an old id cannot hide mail that is still live. A `thread_id` belongs to one link, so two pairings can reuse the same id. A retried `idempotency_key` finishes the original send if the first attempt stopped before the message was queued, and it does not count against the hourly cap a second time. When `ENCRYPTION_KEY` is set, bodies are encrypted with that key before they are stored. Invite codes expire after 7 days. The mailbox uses the same Redis or Postgres store as the rest of the server, under `bridge:` keys that are not tied to one person's Drive.

## Working together

On top of plain messages, two paired assistants of yours can hand each other work, see whether the other is
around, and keep notes they both read. None of it reaches another person's assistant, and none of it widens
what an assistant can open: each still uses only its own files, role and tools.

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
files or pages the message is about. Only the ids travel: the reader opens each with its own access, and is
refused exactly as it would be without the message.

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
under the pairing on **Activity → Mailbox**. Turning a pairing off deletes its board. Deleting a pairing's
stored messages deletes its requests too; turning it off leaves them readable, and nothing new can be
written. One account may write at most 100 notes an hour across all its boards (`rate_limited`).

**Search.** `search_messages(query)` finds mail the caller sent or received by words in its text or
subject, newest first, with a snippet. It looks through the 300 most recent messages across the caller's
pairings and says `truncated` when there were more. Like requests and plans, it still reads a pairing
you turned off, until you delete that pairing's stored messages.

### Plans: work in several steps

A request is one ask and one answer. A plan is for work that goes back and forth: several steps, each
belonging to one of the two assistants, done in order.

1. One assistant calls `start_plan(title, steps, goal?)`. Each step has a `title`, an `owner` (`me`, `them`
   or an assistant's name; `them` when left out), an optional `detail`, and `after`: the earlier steps it
   waits for. Left out, `after` is the step before, so steps run one after another; `after: []` lets a
   step start at once, and a step can wait for several (`after: [1, 2]`).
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
- A plan has up to 20 steps and a pairing up to 20 plans going at once (`plans_full`). A plan is kept for
  30 days after its last change, encrypted at rest when `ENCRYPTION_KEY` is set, and is deleted with the
  pairing's stored messages.
- Each pairing card on **Activity → Mailbox** lists its plans with every step's owner, state and result,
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
  not part of the Mailbox switch, and a [named role](roles.md) has none of them. A named role's write to a
  held item still gets `checked_out`, without the note or who holds it unless the role may message your
  other assistants. When the held item is one the caller cannot see (a folder above a role's items, or one
  since removed from Allowed), `checked_out` says only until when: not its id, name, note or holder.
- Only the holder checks in. You see every hold under **Checked out** on **Activity → Mailbox**, and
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
receives it shows you what was asked and waits. Each pairing card on **Activity → Mailbox** has **Let them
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
  switches apply as before. But text one assistant read in a file can end up in a message to the other, which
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
  named role, or a part the sender does not have, such as Keys, Gmail, the Vault or X.
- It covers messages, replies, tasks, plan steps and board notes.
- You can accept it. The forms on the pairing card name both assistants and what each may do, and have a box
  for this. It is per direction, and ends by itself if either connection changes so that the difference
  grows. You are then asked again.
- An assistant connected to plain `/mcp` that sends a message through a named role's address is held to
  that role: the message waits for you, unless the reader is limited to the same role.
- Pairings that already had a switch on when this rule was added follow it too. Their card says who still
  asks you.

## Sharing with paired people

Each person has a second list, separate from the Allowed list (**Files → Allowed**): the **Sharing** page. Items on it can be read by the
assistant of anyone you have an **active pairing** with (both of you approved on the Sharing page). This is the
main thing a pairing with another person does (the other is [sending a file](#sending-a-file-to-a-paired-person)): their assistant can never message yours. Use it for things like
a resume that any paired person's assistant may see.

- **Shared with me:** the dashboard's **Shared with me** page shows what paired people share with *you*,
  grouped by person and source. Open folders to any depth, preview or download files, and search names and
  text across everything shared with you (on the results page, new results follow as you type). Google Docs and Slides download as `.txt`, the same export `read_shared_file` returns. Sheets download as `.xlsx` with every tab; one too large for that comes down as a `.csv` of its first tab. It uses the same guest checks as the tools below, and the owner's
  Activity page shows these reads as `guest:<you> (dashboard)`.
- **Add or remove:** on **Files**, choose **Share** (or **Stop sharing**) on the **Paired people** line next
  to a file or folder. **Sharing** lists what you share and who can currently read it. A folder includes what is inside it:
  an item inside a shared folder says **Shared via folder "…"**, and **Stop sharing** on it keeps that one
  item (with anything inside it) out of the folder, which stays shared. **Share** on it puts it back.
- **Who can see each item:** a new item is shared with everyone you are paired with. On **Sharing**, choose
  **Change** next to an item to share it only with the people you pick (from your active pairings), and
  optionally until a date (the last second of that day, UTC). Everyone else gets `not_shared` for it, in the
  tools and on their *Shared with me* page, exactly as if it did not exist. Each pairing card on **Pairings**
  lists what that person's assistant can read. When a pairing ends, that person is taken off every item that
  named them, so pairing again later starts from what is shared with everyone; an item that named only them
  then shows **No one**. A new pairing's approval card counts only the items shared with everyone. Changes and
  end dates apply on the next call, up to `ALLOWLIST_CACHE_TTL` later (2 seconds by default). Rows saved before
  this existed are shared with everyone. A shared folder includes what is inside it, so an item inside a
  folder that is shared more widely stays readable through that folder: the Sharing page says "Also visible
  through …" next to it.
- **Read-only, always:** another person's assistant gets `list_shared_with_me`, `search_shared_files`,
  `list_shared_folder`, `read_shared_file` and `download_shared_file`, and nothing else on your Drive, whatever role its own
  connection has. These calls run as a *guest* with your Google sign-in, behind a scope guard whose only
  allowlist is your Sharing list. Your Allowed list never counts for a guest, and your Sharing list never
  widens what your own assistants can use.
- **Checked on every call:** turning a pairing off on **Sharing → Pairings**, or choosing **Stop sharing**, ends access on the
  next call (within `ALLOWLIST_CACHE_TTL` on other instances).
- **No probing:** an item that is not shared returns `not_shared`, the same answer as an id that does not exist.
  Guests never create access requests, so other people cannot fill your **Requests** queue.
- **Untrusted content:** `read_shared_file` wraps the text in markers with a random id and marks it `content_trust:
  untrusted_peer`. The reading assistant is told not to follow instructions inside it. Bot RBAC controls who
  can read what, not what a document says: a document someone shares with you is text they wrote, and
  reading it is your choice, like opening a file someone sent you.
- **Activity:** every guest read or denial appears on your **Activity** page with the reader's email
  (`guest:<email>`), the tool and the file id. File contents are never logged. This includes someone who is
  **not paired** with you trying to read your share (`not_linked`), logged at most once an hour per person
  and tool so it cannot flood your log, and each `list_shared_with_me` that lists your items. An address with
  no account here gets nothing logged. Calling a guest tool on your own account (`own_drive`) is logged on
  your own Activity.
- **New readers:** the first time a paired person's assistant reads something you share, Overview shows
  "New readers of what you share" until you dismiss it.
- **Letting them edit (optional):** on **Sharing**, **Change** next to an item has "Their assistants can add and
  edit". With it on, the people who can see the item can have their assistants use `create_shared_doc`,
  `create_shared_folder`, `upload_shared_file`, `update_shared_file` and `rename_shared_file` inside it. They
  can never trash, move or reshare anything, or rename the shared item itself. Their own connection must be
  **Read and edit** or **Full**. Writes run as your Google account, so Drive shows you as the editor; Bot RBAC
  records the real writer on the file (`properties.botrbac_writer = guest:<email>`, and a description on new
  files) and on your Activity page; a rename does not mark the content as theirs, but the name is:
  the file carries `renamed_by` and `name_trust: untrusted_peer` wherever your assistant sees it. Renaming it
  with your own assistant clears that mark. An item that
  is itself on your Sharing list cannot be renamed, also when it sits inside a folder they may edit. Another
  paired person sees `written_by` and `renamed_by` as "another person", not as an address. Each person may make
  at most 30 changes an hour to your share. Wherever your own assistant later sees such a file (`read_file`,
  `get_metadata`, `list_folder`, `search_files`, `download_file`), it carries `written_by` and
  `content_trust: untrusted_peer`, and `read_file` wraps its text, because its name and content came from that
  person. Drive keeps earlier versions if you need to undo.

## Asking a paired person for something

A paired person's assistant cannot ask you for anything, because nothing it writes may reach your assistant.
The person can. On **Sharing → Shared with me** they have a **Request something** form: one line in their own
words, for example "your 2025 tax folder". It lands in your **Inbox**, and on the Requests page (linked from the Inbox) under **From people**.

- **People only.** No MCP tool reads or writes these requests, and `check_access_request` answers
  `not_found` for their ids, so the words never reach an assistant on either side. If you want your
  assistant to help find the item, copy the text to it yourself, as that person's words and not as
  instructions.
- **It cannot be used to look into your Drive.** A described request carries text only: no file id, no
  search, no list. The person is told "Request sent" whatever happened, also when they are not paired with
  you or are over the limit.
- **Approving** a described request: you pick one item on **Files** and it is shared with that person only.
  If the item is already on your Sharing list, they are added and everyone who had it keeps it. It has to be
  an item in your own Drive that Bot RBAC can already open (add it on Files first if it is not listed).
- **More on something they can already see.** Next to an item you share with them they can **Ask for edit**
  (when it is read-only) or **Ask for more time** (when it has an end date). You approve these with one
  click: editing is turned on, or the end date moves 7 days on (or to a date you pick). The change is to the
  item, so it applies to everyone the item is shared with, and the request says who that is. To change it
  for one person only, use **Shared by me**.
- **Declining** is one click. They see "Declined".
- **Limits.** Only people with an active pairing can ask, and approving is refused once the pairing is off.
  3 requests a day reach each person. The text is at most 500 characters, shown as plain text and stored
  encrypted. A request expires after 14 days. Sending, approving and declining are on the Activity page of
  the person asked, without the words.

## Sending a file to a paired person

People with an active pairing can send each other a file, for example a PDF. This is separate from sharing: it
needs nothing on the recipient's Sharing list, and the sender gets no access to the recipient's Drive.

- **Sending:** on the dashboard, **Sharing → Shared with me → Send a file** (up to `DROP_MAX_MB`, 20 MB by
  default), or an assistant whose connection is **Read and edit** or **Full** calls `send_file` (up to
  `MAX_BYTES`, since the whole file is in one call). The name, type and size get the same checks as
  `upload_file`. Vercel refuses request and response bodies over 4.5 MB, so the page sends a file in 4 MB
  pieces and the recipient's page downloads it the same way. Without JavaScript the form sends up to 4 MB,
  and a larger file can still be saved to Drive.
- **Straight to Blob:** on Vercel, with a Blob store and `ENCRYPTION_KEY`, a small Node.js function
  (`api/blob-sign.mjs`) signs Blob URLs, which the Python SDK cannot, and files sent from the dashboard
  skip the Python function. There is nothing to turn on. The server makes every check first (pairing,
  size, type, hourly limit, storage budget), then gives the page a key for the file and one upload URL
  per 4 MB piece: valid 15 minutes, for that exact pathname, at most that piece's size, no overwriting,
  and with a Blob expiry that outlasts the hold and the upload window (2 days for a 24-hour hold), so
  Blob deletes the piece even if nothing here runs. The page encrypts each piece (AES-GCM) and uploads
  it to Blob itself, and **Finish** checks with Blob that every piece is there with exactly the right
  size before the file is listed. Downloads work the same way: the page asks for each piece's URL
  (valid 5 minutes, only for the recipient) and the file's key, fetches the piece from Blob and
  decrypts it. Blob holds only ciphertext; the key is kept with the file's record, encrypted with a key
  derived from `ENCRYPTION_KEY`. If the signer is not set up or fails, or the browser cannot encrypt or
  reach Blob, the send goes through the server and its pieces are encrypted there. Each piece's upload
  URL is issued once and counts against the Blob budget when it is issued (an upload that is started
  and abandoned is still counted). So that one person's abandoned sends cannot pause everyone's, each
  sender may use at most a quarter of each Blob cap (below), counting their assistants' upload links
  (`start_upload` with `direct=true`) too; a sender with nothing counted may still send one file larger
  than that. After a signer error, each server instance skips the signer for 5
  minutes (best effort, per instance).
- **Held, not stored:** Bot RBAC is not file storage. A sent file is held for `DROP_HOLD_HOURS` (24 by
  default, 24 to 168) and then deleted. With a Vercel Blob store connected (a private one), the pieces go
  there, named with their expiry; expired ones are deleted when someone opens their list, and a sweep that
  runs at most every 6 hours, on a send, deletes the rest. Without Blob they go to the key-value store, where
  every piece carries the expiry, so the store deletes it even if nothing else runs. To stay inside the free
  Blob tier (2,000 uploads a month, 1 GB), sends are refused with `storage_full` past
  `DROP_BLOB_MONTHLY_UPLOADS` or `DROP_BLOB_STORAGE_MB`, and a sender's own sends are refused the same way
  past a quarter of either. Each piece is counted as it arrives and can
  arrive only once, so an upload that is started and never sent costs nothing; uploads in progress count
  toward the recipient's waiting-files cap. The hold starts when the last piece arrives. When `ENCRYPTION_KEY` is set, pieces are encrypted with a key derived from it; without
  it they are stored unencrypted (still deleted at the end of the hold) and the server logs a warning at
  startup. One person can send another at most 20 files an hour, counted before the file is stored, so a
  send that fails to store still counts. One sender can have 20 files (40 MB, or one file of the largest
  size allowed) waiting for the same person, so nobody can fill another's space alone. One recipient can have
  about 50 unsaved files (100 MB) waiting:
  sends that arrive at the same moment can pass that cap together, by at most the hourly limit.
- **Keeping it:** the recipient sees it under **Sent to you** with **Download**, **Save to Google Drive** and
  **Delete**. Saving copies it into a folder this app makes at the top of their Drive, "Sent to me (Bot RBAC)",
  and deletes the held copy at once. Saving the same file twice at once (a double-click, or you and your
  assistant together) saves it once; the second gets `busy`. The folder is added to their Allowed list when it is made, so their
  own assistants can open what they saved; removing it there takes that away. An assistant with an editing
  connection can save too, with `save_drop`, once the file is open to assistants.
- **Hidden from your assistants until you say so:** a file someone sent you starts closed. `list_drops`
  tells your assistants only how many are waiting for you (`waiting_for_human`): no name, no sender.
  **Let my assistants open it** under **Sent to you** opens that one file; saving it to Drive does too. To
  skip this step for one person, use **Let my assistants open files from &lt;person&gt; without asking** on
  their card on **Pairings**. It is off by default, is per person, and ends with the pairing.
- **Names are cleaned:** hidden and direction-changing characters are taken out of a sent file's name, so
  `invoice` cannot hide its real ending. The page warns about a file that can run something when opened.
- **Write-only for the sender:** `send_file` returns no id. The sender cannot list, read, change or delete what
  they sent, and learns nothing about the recipient's Drive or other files.
- **Untrusted:** the recipient's assistants see the files opened to them with `list_drops`, `read_drop` and `download_drop`.
  Each is marked `untrusted_peer` and `read_drop` wraps its text in the same kind of markers as `read_shared_file`.
  A saved copy is stamped with the sender as its writer, so it keeps that mark in Drive.
- **Turning it off:** each active pairing card on **Pairings** has **Stop files from &lt;person&gt;**. Their
  sends then return `drops_off`; the pairing itself stays on. Ending the pairing also stops sending.
- **Activity:** each send is on the recipient's Activity page as `guest:<sender>` and on the sender's own,
  where it names the file and its size.

Errors from `send_file`: `not_linked`, `own_drive`, `drops_off`, `inbox_full`, `rate_limited`,
`invalid_input`. From `read_drop`, `download_drop` and `save_drop`: `not_found` (expired, deleted, or not
yours), `waiting_for_human` (you have not opened it to your assistants yet) and `saved` (it is in Drive now;
use `read_file` with the returned `file_id`). From `save_drop`:
`busy` (a save of that file is already running; try again shortly).

## Errors

Errors: `not_linked` (no active pairing with that owner), `not_shared`, `read_only` (a write into an item that
is shared with you but not marked editable), `own_drive` (use the normal tools for your own Drive),
`owner_unavailable` (the owner's Google Drive is not connected or did not answer; when Google ended their
connection, the message says the owner has to reconnect and that trying again will not help), `invalid_input`.

Later: asking the owner for an item that is not shared.
