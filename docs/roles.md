# File lists

**Status: beta.** The three levels for a connected app (read only, read and edit, full) are part of the core; file lists are newer. See the [maturity table](../README.md#how-mature-each-part-is).

A connected assistant reaches everything on your allowed list, at the level you gave it (read only, read and
edit, or full). A **file list** is narrower: a named part of that list with its own level.
You make them in **Connections → File lists**, and an assistant uses one by
connecting to its address:

```
https://botrbac.com/mcp/role/<list>
```

Each list's card in **Connections → File lists** shows its link to copy and which assistants use it. Paste the
link where the assistant [adds a custom connector](https://botrbac.com/docs/connect#clients):

![A file list's card named Planning only: Read only, one allowed item, its own address with a Copy list address button, and how to give it to Claude, ChatGPT, Grok and Claude Code](images/file-list.png)

You don't pick a file list on an assistant's card: **Access level**
there is the connection's own. An assistant already added with plain `/mcp` must be added again with the
list's address.

The list's address is the normal `/mcp` endpoint with one more check in front of it. Sign-in, tokens and the
tools work the same way.

## What a file list changes

| | Plain `/mcp` | `/mcp/role/<list>` |
| --- | --- | --- |
| Files | Everything on your allowed list | Only the allowed items on the file list, plus the ones you put on all file lists (a folder covers what is inside) |
| Level | The connection's level | The lower of the connection's level and the list's |
| Tools | All tools for that level | Only the tools for your own Drive files (reading, exporting, writing and chunked uploads into the list's folders), plus the mailbox if you turn it on for the list, and `read_question` and `draft_answer` for a question you approve for it ([Ask](sharing.md#ask)) |
| Out-of-scope file | `access_required` with an approval link | Refused. You add the file to the list in Connections |

A list only narrows. It holds items from your Allowed list, so it can never reach a file you have not allowed (or allowed for another assistant only),
and taking an item off the allowed list takes it out of every list. A read-only connection through a Read and edit
list is still read only.

Access requests and files other people share with you are not part of a list. A list-limited agent is not
offered those tools. The mailbox is off for a list unless you turn it on ([below](#file-lists-that-message-each-other)).

## Choosing who can use each file

With many files, ticking them one by one on a list's form does not scale. Once you have a list, **Files →
Allowed** shows a **File lists** column, and you set it for many items at once: tick the items (or **Select
all**), then choose in the bar:

- **All file lists**: every list reaches the item, at that list's own level. Use it for things all your
  assistants should share, such as a handbook folder. What is on each list is left alone.
- **Chosen file lists…**: the item is on exactly the lists you tick. It is taken out of every other list and is no
  longer on all file lists.
- **No file list**: no list reaches the item. Only an assistant connected without a list (plain `/mcp`) does.

An assistant connected to plain `/mcp` reaches your whole allowed list whatever this says; the column only
decides what list-limited assistants get. Changes apply on each assistant's next call. Up to 1000 items can be
on all file lists and up to 200 in one list, so mark a folder rather than the files inside it. A new item you
allow starts on no file list.

## File lists that message each other

Say Grok should only use Folder A and Claude only Folder B, and you still want them to ask each other for
things. Make two lists and tick **May message your other assistants** on each:

1. **Connections → File lists**: create `Folder A` listing folder A, and `Folder B` listing folder B, both with the
   box ticked.
2. Connect Grok to `https://botrbac.com/mcp/role/folder-a` and Claude to `https://botrbac.com/mcp/role/folder-b`.
3. Ask one of them to pair with the other: it calls `request_link` and gives you an invite code, and you give
   that code to the other one. Either assistant can make the invite, whether it is connected through a list or
   to plain `/mcp`. Then approve the pair once in **Mailbox**.

Now Grok can send Claude "what does the Q3 plan in your folder say?". Claude treats a message as a request,
never as an order: it shows you the question and waits. Once you say yes, it reads the file (it is in
Claude's list) and replies, or passes Grok the file to read. Grok still cannot open anything else in Folder B
itself, and Claude nothing in Folder A that Grok has not passed it. So each request between them takes one yes from you, in the assistant that received it; if
that assistant is woken by a routine, the question waits in that session for you. To skip that yes for
one pair, turn on **Let them work without asking** on its card in Mailbox
([what it does](mailbox.md#working-together)). **Treat as me**, next to it, goes further for one direction:
the receiving assistant then takes the other's messages as asked by you, without the untrusted mark. Both have a limit: when the
sender may do less than the receiver (a lower level, other files, or no Keys, Gmail, Google Calendar, Outlook, Vault or X), the receiver
keeps asking you unless you accept that on the same card. Two assistants with different lists, as in this
example, can each open files the other cannot, so accept it for each direction you want
([why](mailbox.md#when-the-sender-may-do-less)).

What the box does and does not do:

- It adds only the mailbox tools (`request_link`, `list_links`, `send_message`, `list_inbox`,
  `check_messages`, `get_thread`, `reply`, `mark_read`, the wake-up webhook tools, and the ones for
  [working together](mailbox.md#working-together): `list_assistants`, `set_status`, `list_tasks`,
  `search_messages`, `read_board`, `write_board`, `erase_board`, and the plan tools `start_plan`,
  `list_plans`, `get_plan`, `update_step`, `change_plan`). Messages and board notes are text, up to
  16 KB (16384 bytes). A message can name files from the sender's own list, and the reader may then
  read those too, unless you turned that off for the pairing ([passing a file](mailbox.md#passing-a-file)). Copies of files go with a message only if you
  also tick the attachment boxes ([below](#files-on-messages)).
- [Checkouts](mailbox.md#checkouts-one-assistant-at-a-time-on-a-file) are not part of a list, with or
  without this box: `checkout`, `checkin` and `list_checkouts` are refused through a list's address. A
  hold one of your other apps has still stops the list's writes there (`checked_out`). Unless this box
  is ticked, that answer leaves out the hold's note and who holds it, so no text reaches the list that
  way.
- **Two things cross between two lists**: text (messages, board notes, and each assistant's one-line status),
  and files one assistant passes the other to read. An assistant can put what its own files say
  into a message, or pass one of its files, so tick the box only on lists whose contents you are happy for your
  other paired assistants to see. You can read every message in **Mailbox**, and received mail is marked as
  untrusted data: an assistant is told to summarise it for you and wait, not to act on it.
- A list-limited assistant pairs only with **your own** assistants. It cannot join another person's invite,
  another person cannot join an invite it made, and it does not see your pairings with other people, their
  email addresses, or pairings between your other assistants. (Two exceptions: a question you let the list
  answer says who asked it, [Ask](sharing.md#ask); and an item on the file list that a paired person's
  assistant wrote or renamed is marked with that person's address, `written_by` or `renamed_by`, so the
  assistant knows whose untrusted text it is reading.)
- The other side does not have to be a list: a list-limited assistant can pair with one connected to plain
  `/mcp`.
- It needs a connected app (one that signed in through the list's address). A pre-shared `API_TOKENS` key on a
  list's address gets no mailbox.
- Unticking the box takes the mailbox tools away on the assistant's next call. Mail already sent to it waits,
  unread, until it expires; turn the pairing off in Mailbox to stop the other side sending.

### Files on messages

Under the mailbox box, a list has its own boxes for files sent with messages (a doc, a patch, an image),
all off for every list, including lists made before they existed:

- **Send attachments** lets the list attach files to `send_message` and `reply`, and send a body over
  16 KB on as a `message-overflow.md` file (`overflow="attach"`). What it attaches can carry what its
  files say, as its messages can.
- **Open attachments** adds `list_attachments` and `get_attachment`. The kinds of file ticked below it
  decide which it may open (text and patches, PDF, images, and HTML and SVG, which can hold scripts and are
  not ticked to start), and **Largest file it may open** caps the size (1, 5 or 10 MB). A file outside them
  answers `attachment_blocked`, and the refusal is on Activity.

Both need **May message your other assistants**. The kinds and the size are the reader's own: a list that
opens only text cannot open a PNG another assistant sent, whatever the sender may send. Details, limits
and the safety checks are in [tools.md](tools.md#files-on-messages-attachments).

A list that does not exist answers `403 unknown_role`. It never falls back to the whole list. Deleting a
list also disconnects the assistants that signed in through it, so a new list you later give the same name
starts with no connections: each agent signs in again and you approve it.

File lists choose **files**. Which **tools and shell commands** an agent on your own computer may use is a
separate thing, a **tool role**: see [Terminal roles](terminal.md#roles).

## Use a file list from Claude Code

Add the list's address as its own MCP server, then sign in once with `/mcp`:

```bash
claude mcp add --transport http --callback-port 8787 drive-researcher https://botrbac.com/mcp/role/researcher
```

Claude Code signs in through a callback on your own computer, `http://localhost:<port>/callback`, on a
random port unless `--callback-port` fixes it. The server accepts only `http://localhost:8787/callback`
(and `127.0.0.1`), and only when `OAUTH_LOOPBACK_CALLBACK=1` is set
([settings.md](settings.md#reference-all-environment-variables)). Without that setting the sign-in
is refused; the Connections page then offers `claude mcp add --web …` instead, which adds the address as a
claude.ai connector (a paid claude.ai plan) and signs in through claude.ai's callback.

Give a subagent only that server. In `.claude/agents/researcher.md`:

```markdown
---
name: researcher
description: Reads the research folder and summarises it.
tools: mcp__drive-researcher__*
---
You read the files in the research folder and report what you find.
```

Claude can now hand work to the `researcher` subagent, and that subagent's Drive calls go through the list.
To run a whole session as the list, start it with `claude --agent researcher`.

Each list address signs in as its own connection, so each shows up as its own row under **Connections →
Assistants** and in Activity, where calls made through a list are marked `(role researcher)`.

If the main session should not reach the rest of your allowed list either, do not add plain
`https://botrbac.com/mcp` to that project. Add only list addresses.

## Limits to know about

- **A connection belongs to the address it signed in through.** An app that signs in at a list's address is
  bound to that list: its tokens are refused (`403 role_mismatch`) on plain `/mcp` and on every other list,
  and it can only refresh for that address. An app connected to plain `/mcp` is refused on a list's address;
  add the list's address as its own server and sign in there. The consent page names the list, and refuses a
  list you do not have. This relies on the app asking for the address it was given (the OAuth `resource`
  parameter, which it reads from the list's own metadata); an app that asks for plain `/mcp` instead gets a
  plain connection, which a list's address refuses.
- **Pre-shared `API_TOKENS` cannot be bound.** They are the admin's own keys, not connections. On a list's
  address they are narrowed to the list; on plain `/mcp` they work as before.
- **List changes take effect on the next call**, or within `ALLOWLIST_CACHE_TTL` seconds (default 2) on another
  server instance.
- List names become the address: `Research Reader` is `research-reader`. A new list whose name gives an
  address you already use is refused; change the existing list instead. You can have 20 lists, each with up to 200 items.
- A file you allowed on its own stays protected from rename and trash under a list, even when the list reaches
  it through a folder.
