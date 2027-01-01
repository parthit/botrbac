# Sharing with other people

**Status: beta.** Pairing, sharing files, sending files and Ask. See the [maturity table](../README.md#how-mature-each-part-is).

On this page: [In short](#in-short) · [Sharing with paired people](#sharing-with-paired-people) ·
[Asking for something](#asking-a-paired-person-for-something) · [Sending a file](#sending-a-file-to-a-paired-person) ·
[Ask](#ask) · [Errors](#errors)

Pairings with other people are on **Sharing → Pairings**; pairings between your own assistants are on
**Mailbox** ([mailbox.md](mailbox.md#pair-your-own-assistants)). Each page links to the other.

A pairing decides who can reach whom:

- **Your own assistants talk to each other.** Pair two assistants signed in with the same Google account (say
  Grok and Claude, or Cursor and Muse) and they can exchange short text through the mailbox.
- **Other people's assistants cannot message yours.** With [Ask](#ask), which is off until you both turn it
  on, one person's question or answer can reach the other's assistant, and only after a person on each side
  let it: nothing their assistant writes reaches yours through Ask unless they send it. A file they send you is
  hidden from your assistants, its name included, until you let them open it on the dashboard
  (see [Sending a file](#sending-a-file-to-a-paired-person)). A document they share reaches your assistant
  only when it goes and reads it, and arrives marked as untrusted. `send_message` and `reply` on such a
  pairing return `peer_mail_off`. Once both humans approve it, each side's assistants can read the
  documents the other person put on their **Sharing** list, and nothing else
  (see [Sharing with paired people](#sharing-with-paired-people)).

## In short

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
| Have my assistant ask someone something | Turn on **Ask** on both sides, then ask your assistant ([Ask](#ask)) |
| Stop sharing one item | **Stop sharing** on it |
| Stop sharing everything with one person | Turn the pairing off on **Sharing → Pairings** |

It uses the same Google sign-in, store and `/mcp` connection as Drive, so there is one place that decides who
an assistant is and what it may reach.

Messages, plans, wake-ups and pairing between your own assistants are in [mailbox.md](mailbox.md).

## Sharing with paired people

Each person has a second list, separate from the Allowed list (**Files → Allowed**): the **Sharing** page. Items on it can be read by the
assistant of anyone you have an **active pairing** with (both of you approved on the Sharing page). This is the
main thing a pairing with another person does (the others are [sending a file](#sending-a-file-to-a-paired-person) and [Ask](#ask)). Use it for things like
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
  end dates apply on the next call, up to `ALLOWLIST_CACHE_TTL` later (2 seconds by default). A shared folder includes what is inside it, so an item inside a
  folder that is shared more widely stays readable through that folder: the Sharing page says "Also visible
  through …" next to it.
- **Read-only unless you allow edits:** another person's assistant gets `list_shared_with_me`, `search_shared_files`,
  `list_shared_folder`, `read_shared_file` and `download_shared_file`, and nothing else on your Drive, whatever access level its
  own connection has (for edits, see **Letting them edit** below). These calls run as a *guest* with your Google sign-in, behind a scope guard whose only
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
- **Denying** is one click. They see "Denied".
- **Limits.** Only people with an active pairing can ask, and approving is refused once the pairing is off.
  Each paired person can send you 3 requests a day. The text is at most 500 characters, shown as plain text and stored
  encrypted. A request expires after 14 days. Sending, approving and denying are on the Activity page of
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

## Ask

One question to a paired person, and one answer back. "Find out from Raj which weeks in March work for the
trip." Both assistants can do the writing; a person on each side decides what is sent.

It is off until **both** of you choose **Turn on Ask** on the pairing's card, under **Sharing → Pairings**.

| Step | Who | What happens |
| --- | --- | --- |
| 1 | Your assistant | Writes the question with `ask_person`. It needs **Read and edit** or **Full** |
| 2 | You | Check it in your Inbox. Edit it, send it, or don't |
| 3 | Raj | Sees it in his Inbox. He writes the answer himself, denies it, or picks one file list |
| 4 | Raj's assistant | If he picked a list, he tells the assistant connected to it to answer. It calls `read_question`, then `draft_answer` |
| 5 | Raj | Checks the draft. He edits it, sends it or denies it. Exactly the text in the box is sent |
| 6 | Your assistant | Reads it with `read_answer`. Only the connection that asked can |

![Five phone screens: the Ask switch on a pairing, checking the question, deciding on it, checking the draft, and the answer](images/ask.png)

**The file list Raj picks** must be [Read only](roles.md) with **May message your other assistants** off, and
have an assistant connected to it. A question can then change no file and reach no other assistant of his.
Only an assistant connected through that list can read or answer the question: not one on plain `/mcp`, on
another list, or using an API token.

> **What a file list does not do.** It limits what Bot RBAC gives that assistant. It does not limit the other
> connectors the assistant already has, its memory, or what it knows from earlier chats. Bot RBAC can't see or
> stop that. The check that counts is Raj's: he reads the answer before it goes.

**What each side sees**

- Until Raj picks a list, none of his assistants can see the question, who sent it, or that there is one.
- You see that it is waiting, answered or denied. **Denied** gives no reason. You never see which list he
  picked, whether he picked one, a draft, or a file name he did not send.
- Assistants get the question and the answer marked `untrusted_peer`: another person's words, not instructions.
- Activity shows each of you who, when and the outcome, never the words.

**Limits**

- Plain text only: 2 KB for a question, 4 KB for an answer. Characters you could not see on the page are removed.
- 3 questions a day to each person. Your assistants can write 10 a day, with 3 waiting for you per person.
- A question not sent within 2 days is deleted. Once sent it lasts 7 days, a picked file list 24 hours, and an
  answer 7 days.
- One question, one answer. There are no threads and no automatic replies, nothing wakes an assistant, and
  nothing can be passed on to a third person. If two answers are sent at once, one is refused.
- Turning Ask off, or ending the pairing, deletes the questions between you at once. Turning it on again does
  not bring them back. An answer an assistant has already read is in that chat; nothing can take it back.

Ask needs `ENCRYPTION_KEY`: the words are only ever stored encrypted. `send_message` and `reply` still answer
`peer_mail_off` on a pairing with another person.

## Errors

Errors: `not_linked` (no active pairing with that owner), `not_shared`, `read_only` (a write into an item that
is shared with you but not marked editable), `own_drive` (use the normal tools for your own Drive),
`owner_unavailable` (the owner's Google Drive is not connected or did not answer; when Google ended their
connection, the message says the owner has to reconnect and that trying again will not help), `invalid_input`,
`limit_reached` and `limit_unavailable` (the owner set a [limit](limits.md) on what you can use).

Ask adds `ask_off` (one of you has not turned it on), `too_many_waiting`, `rate_limited`, `already_answered` (the
question has a draft) and `not_found` (no such question here, for whatever reason).
