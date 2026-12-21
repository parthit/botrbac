# File lists (named roles)

**Status: beta.** The three levels for a connected app (read only, read and edit, full) are part of the core; named roles are newer. See the [maturity table](../README.md#how-mature-each-part-is).

A connected assistant reaches everything on your allowed list, at the level you gave it (read only, read and
edit, or full). A **named role** is narrower: a named part of that list with its own level. The dashboard
calls one a **file list**. You make them in **Connections → File lists**, and an assistant uses one by
connecting to its address:

```
https://botrbac.com/mcp/role/<role>
```

Each list's card in **Connections → File lists** shows its address, which assistants use it, and the steps to add
it in Claude, ChatGPT, Grok and Claude Code:

![A file list's card named Planning only: Read only, one allowed item, its own address with a Copy list address button, and how to give it to Claude, ChatGPT, Grok and Claude Code](images/file-list.png)

You don't pick a role on an assistant's card: the **Can** setting
there is the connection's level. An assistant already added with plain `/mcp` must be added again with the
role's address.

The role's address is the normal `/mcp` endpoint with one more check in front of it. Sign-in, tokens and the
tools work the same way.

## What a role changes

| | Plain `/mcp` | `/mcp/role/<role>` |
| --- | --- | --- |
| Files | Everything on your allowed list | Only the allowed items the role lists, plus the ones you marked for every assistant (a folder covers what is inside) |
| Level | The connection's level | The lower of the connection's level and the role's |
| Tools | All tools for that level | Only the tools for your own Drive files (reading, exporting, writing and chunked uploads into the role's folders), plus the mailbox if you turn it on for the role |
| Out-of-scope file | `access_required` with an approval link | Refused. You add the file to the role in Connections |

A role only narrows. It lists items from your allowed list, so it can never reach a file you have not allowed,
and taking an item off the allowed list takes it out of every role. A read-only connection through an editor
role is still read only.

Access requests and files other people share with you are not part of a role. A role-limited agent is not
offered those tools. The mailbox is off for a role unless you turn it on (next section).

## Choosing who can use each file

With many files, ticking them one by one on a role's form does not scale. Once you have a role, **Files →
Allowed** shows a **Who can use it** column, and you set it for many items at once: tick the items (or **Select
all**), then choose in the bar:

- **Every assistant**: every role reaches the item, at that role's own level. Use it for things all your
  assistants should share, such as a handbook folder. What each role lists is left alone.
- **Chosen roles…**: exactly the roles you tick list the item. It is taken out of every other role and is no
  longer for every assistant.
- **No role**: no role reaches the item. Only an assistant connected without a role (plain `/mcp`) does.

An assistant connected to plain `/mcp` reaches your whole allowed list whatever this says; the column only
decides what role-limited assistants get. Changes apply on each assistant's next call. Up to 1000 items can be
for every assistant and up to 200 in one role, so mark a folder rather than the files inside it. A new item you
allow starts as **No role**.

## Roles that message each other

Say Grok should only use Folder A and Claude only Folder B, and you still want them to ask each other for
things. Make two roles and tick **May message your other assistants** on each:

1. **Connections → File lists**: create `Folder A` listing folder A, and `Folder B` listing folder B, both with the
   box ticked.
2. Connect Grok to `https://botrbac.com/mcp/role/folder-a` and Claude to `https://botrbac.com/mcp/role/folder-b`.
3. Ask one of them to pair with the other: it calls `request_link` and gives you an invite code, and you give
   that code to the other one. Either assistant can make the invite, whether it is connected through a role or
   to plain `/mcp`. Then approve the pair once under **Activity → Mailbox**.

Now Grok can send Claude "what does the Q3 plan in your folder say?". Claude treats a message as a request,
never as an order: it shows you the question and waits. Once you say yes, it reads the file (it is in
Claude's role) and replies. Grok still cannot open anything in Folder B itself, and Claude nothing in
Folder A. So each request between them takes one yes from you, in the assistant that received it; if
that assistant is woken by a routine, the question waits in that session for you. To skip that yes for
one pair, turn on **Let them work without asking** on its card under Activity → Mailbox
([what it does](sharing.md#working-together)). **Treat as me**, next to it, goes further for one direction:
the receiving assistant then takes the other's messages as asked by you, without the untrusted mark. Both have a limit: when the
sender may do less than the receiver (a lower level, other files, or no Keys, Gmail, Vault or X), the receiver
keeps asking you unless you accept that on the same card. Two assistants with different roles, as in this
example, can each open files the other cannot, so accept it for each direction you want
([why](sharing.md#when-the-sender-may-do-less)).

What the box does and does not do:

- It adds only the mailbox tools (`request_link`, `list_links`, `send_message`, `list_inbox`,
  `check_messages`, `get_thread`, `reply`, `mark_read`, the wake-up webhook tools, and the ones for
  [working together](sharing.md#working-together): `list_assistants`, `set_status`, `list_tasks`,
  `search_messages`, `read_board`, `write_board`, `erase_board`, and the plan tools `start_plan`,
  `list_plans`, `get_plan`, `update_step`, `change_plan`). Messages and board notes are text, up to
  16 KB (16384 bytes). A message can name file ids, and the reader opens them only if its own role has
  them. Files go with a message only if you also tick the attachment boxes ([below](#files-on-messages)).
- [Checkouts](sharing.md#checkouts-one-assistant-at-a-time-on-a-file) are not part of a role, with or
  without this box: `checkout`, `checkin` and `list_checkouts` are refused through a role's address. A
  hold one of your other apps has still stops the role's writes there (`checked_out`). Unless this box
  is ticked, that answer leaves out the hold's note and who holds it, so no text reaches the role that
  way.
- **Text is the one thing that crosses between two roles**: messages, board notes, and each assistant's
  one-line status. An assistant can put what its own files say
  into a message, so tick the box only on roles whose contents you are happy for your other paired assistants
  to hear about. You can read every message under **Activity → Mailbox**, and received mail is marked as
  untrusted data: an assistant is told to summarise it for you and wait, not to act on it.
- A role-limited assistant pairs only with **your own** assistants. It cannot join another person's invite,
  another person cannot join an invite it made, and it does not see your pairings with other people, their
  email addresses, or pairings between your other assistants. (One exception: a file on the role's list that
  a paired person's assistant wrote or renamed is marked with that person's address, `written_by` or
  `renamed_by`, so the assistant knows whose untrusted text it is reading.)
- The other side does not have to be a role: a role-limited assistant can pair with one connected to plain
  `/mcp`.
- It needs a connected app (one that signed in through the role's address). A pre-shared `API_TOKENS` key on a
  role's address gets no mailbox.
- Unticking the box takes the mailbox tools away on the assistant's next call. Mail already sent to it waits,
  unread, until it expires; turn the pairing off under Activity → Mailbox to stop the other side sending.

### Files on messages

Under the mailbox box, a role has its own boxes for files sent with messages (a doc, a patch, an image),
all off for every role, including roles made before they existed:

- **Send attachments** lets the role attach files to `send_message` and `reply`, and send a body over
  16 KB on as a `message-overflow.md` file (`overflow="attach"`). What it attaches can carry what its
  files say, as its messages can.
- **Open attachments** adds `list_attachments` and `get_attachment`. The kinds of file ticked below it
  decide which it may open (text and patches, PDF, images, and HTML and SVG, which can hold scripts and are
  not ticked to start), and **Largest file it may open** caps the size (1, 5 or 10 MB). A file outside them
  answers `attachment_blocked`, and the refusal is on Activity.

Both need **May message your other assistants**. The kinds and the size are the reader's own: a role that
opens only text cannot open a PNG another assistant sent, whatever the sender may send. Details, limits
and the safety checks are in [tools.md](tools.md#files-on-messages-attachments).

A role that does not exist answers `403 unknown_role`. It never falls back to the whole list. Deleting a
role also disconnects the assistants that signed in through it, so a new role you later give the same name
starts with no connections: each agent signs in again and you approve it.

These roles choose **files**. Which **tools and shell commands** an agent on your own computer may use is a
separate thing, also called a role: see [Terminal roles](terminal.md#roles).

## Use a role from Claude Code

Add the role's address as its own MCP server, then sign in once with `/mcp`:

```bash
claude mcp add --transport http --callback-port 8787 drive-researcher https://botrbac.com/mcp/role/researcher
```

Claude Code signs in through a callback on your own computer, `http://localhost:<port>/callback`, on a
random port unless `--callback-port` fixes it. The server accepts only `http://localhost:8787/callback`
(and `127.0.0.1`), and only when `OAUTH_LOOPBACK_CALLBACK=1` is set
([self-hosting.md](self-hosting.md#reference-all-environment-variables)). Without that setting the sign-in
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

Claude can now hand work to the `researcher` subagent, and that subagent's Drive calls go through the role.
To run a whole session as the role, start it with `claude --agent researcher`.

Each role address signs in as its own connection, so each shows up as its own row under **Settings →
Assistants** and in Activity, where calls made through a role are marked `(role researcher)`.

If the main session should not reach the rest of your allowed list either, do not add plain
`https://botrbac.com/mcp` to that project. Add only role addresses.

## Limits to know about

- **A connection belongs to the address it signed in through.** An app that signs in at a role's address is
  bound to that role: its tokens are refused (`403 role_mismatch`) on plain `/mcp` and on every other role,
  and it can only refresh for that address. An app connected to plain `/mcp` is refused on a role's address;
  add the role's address as its own server and sign in there. The consent page names the role, and refuses a
  role you do not have. This relies on the app asking for the address it was given (the OAuth `resource`
  parameter, which it reads from the role's own metadata); an app that asks for plain `/mcp` instead gets a
  plain connection, which a role's address refuses.
- **Pre-shared `API_TOKENS` cannot be bound.** They are the admin's own keys, not connections. On a role's
  address they are narrowed to the role; on plain `/mcp` they work as before.
- **Role changes take effect on the next call**, or within `ALLOWLIST_CACHE_TTL` seconds (default 2) on another
  server instance.
- Role names become the address: `Research Reader` is `research-reader`. A new role whose name gives an
  address you already use is refused; change the existing role instead. You can have 20 roles, each with up to 200 items.
- A file you allowed on its own stays protected from rename and trash under a role, even when the role reaches
  it through a folder.
