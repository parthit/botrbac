# Outlook

**Status: experimental.** Microsoft's permissions cover the whole mailbox and every calendar, so Bot RBAC's
lists are the only check. It may change or be removed. See the
[maturity table](../README.md#how-mature-each-part-is).

Outlook is two optional connections, next to Google Drive:

- **Outlook** (email). Assistants can **read** and search the mail in the Outlook folders a person allows. If the
  person also allows it, assistants can **save drafts**, which the person checks and sends from Outlook. Nothing
  sends, moves or deletes mail, and no tool for that exists.
- **Outlook Calendar**. Assistants can **see events** in the calendars a person allows. If the person also allows
  it, assistants can **add events**, without guests. Nothing changes or deletes an event, answers an invitation or
  invites anyone, and no tool for that exists.

A person can connect one and not the other. Each has its own list, its own switches and its own Disconnect. Both
work with personal accounts (outlook.com, hotmail.com) and with work or school accounts (Microsoft 365), where an
organization's IT administrator may have to approve Bot RBAC first. The Microsoft account does not have to have the
address the person signs in to Bot RBAC with; Files shows which account is connected.

## Email

Bot RBAC asks Microsoft for `Mail.Read`, which lets the server read the whole mailbox. Microsoft can't limit it to
some folders, so **Bot RBAC's Outlook list is the only limit on assistants**, as for OneDrive, Gmail and X.

On **Files → Outlook**, the person allows **folders they made in Outlook** (by the folder's id, so renaming it keeps
it allowed), or their **Inbox**. The usual setup is a folder such as `Assistant`, filled by hand or by an Outlook
rule with the mail assistants may read.

- Allowing the **Inbox** lets assistants read every email in it, including mail from strangers, which can carry
  instructions aimed at the assistant; the page says so next to it. A message moved out of the Inbox stops being
  readable unless the folder it is in now is allowed too.
- **A folder inside an allowed one is not included.** Allow it itself.
- Outlook's other own folders (Sent Items, Drafts, Archive, Deleted Items, Junk Email and the rest) can't be allowed.
- The page looks through at most 300 folders.

Checked on every call, with what Microsoft says at that moment:

- A message is readable when the folder it is in now is allowed, and that folder is not itself inside Deleted Items
  or Junk Email (deleting a folder in Outlook moves it there).
- A conversation shows only its messages that pass that check. Bot RBAC first asks for the ids and folders only,
  then fetches the allowed messages one at a time, so a message in another folder is never downloaded.
- Search asks once per allowed folder, with the folder in the address, apart from the query, so no query can widen
  it. The folder of every result is checked again before it is returned.

Something not allowed and something that does not exist get the same `outlook_not_allowed` answer.

| Tool | Does |
|---|---|
| `outlook_list_allowed` | The allowed folders (from Bot RBAC's store; Microsoft is not called) |
| `outlook_search(query?, max_results?, folder?)` | Up to 25 messages in the allowed folders (at most 10 folders per call; `folder` picks one), newest first, each with the start of its text |
| `outlook_read_message(message_id, offset?)` | One message: From, To, Cc, Subject, its text, and its attachments' names, types and sizes |
| `outlook_read_thread(thread_id)` | The messages of one conversation that pass the check, oldest first |
| `outlook_create_draft(to, subject, body, cc?)` | Saves a new plain-text email as a draft |
| `outlook_draft_reply(message_id, body, reply_all?)` | Saves a reply to one message as a draft in its conversation |

### Drafts

Off until the person turns it on. On **Files → Outlook → Drafts**, **Let assistants write drafts** opens Microsoft's
screen again and asks for `Mail.ReadWrite`. **Connect Outlook** itself never asks for it.

Microsoft has no permission that only writes drafts: `Mail.ReadWrite` also covers changing and deleting mail. It does
**not** cover sending, which is `Mail.Send`; Bot RBAC never asks for that and refuses a token that carries it. The
Outlook client has two mail writes, a new draft and a reply draft, and a test in `tests/test_outlook.py` fails if it
gains another.

- **Who may.** A connection with **Read and edit** or **Full**, with its own **Outlook drafts** switch on (it starts
  off, and needs **Outlook** on too), and only once the person allowed drafts. Without that the tools answer
  `outlook_drafts_not_granted`.
- **Replies only to mail the person allowed**, with the same check as reading. Microsoft addresses the reply, as
  Outlook's own Reply does, and the result shows who it is addressed to. When the message asks for replies at another
  domain than its sender's, the answer says `"reply_to_differs": true`.
- **Plain addresses only** (`name@example.com`), at most 20 per draft. The body is plain text, at most 50,000
  characters.
- **At most 20 drafts an hour** for one person, new drafts and replies together. Failed tries count too. Each is on Activity.

A draft can carry anything an assistant was given, to any address it writes. Nothing leaves until the person sends it,
so **read a draft before sending it**, recipients first.

## Calendar

Bot RBAC asks Microsoft for `Calendars.Read`, which reaches every calendar. On **Files → Outlook Calendar**, the person
allows **whole calendars**, by id. Nothing is allowed at first, the main calendar included. A calendar someone shares
with the person can be allowed when Outlook lists it; the page says whose it is.

- Events are listed one allowed calendar at a time, with the calendar in the address.
- One event is shown only when the allowed calendar named with it lists that event at its own time.
- An event marked **private** or **confidential** gives its times and the word "Busy", nothing else, and a search never
  finds it.
- Repeated events are shown one by one, each at its own time.

| Tool | Does |
|---|---|
| `outlook_calendar_list_allowed` | The allowed calendars (from Bot RBAC's store; Microsoft is not called) |
| `outlook_calendar_list_events(start?, end?, query?, calendar_id?, max_results?)` | Up to 50 events, soonest first. Without `start` and `end`: from now, for 7 days. At most a year at a time, and 10 calendars |
| `outlook_calendar_read_event(calendar_id, event_id, offset?)` | One event: title, place, organizer, guests and description |
| `outlook_calendar_create_event(calendar_id, title, start, end, time_zone?, location?, description?)` | Adds an event, with no guests |

`start` and `end` are a day (`2026-01-31`) or a time with its UTC offset (`2026-01-31T09:00:00-05:00`). A day
given as `end` is included, and an all-day event ends on its last day. Answers give times in UTC and all-day events as days.

### Adding events

Off until the person turns it on. **Let assistants add events** on Files → Outlook Calendar asks Microsoft for
`Calendars.ReadWrite`. That also covers changing and deleting events; the client's one calendar write is adding a new
event, and the same test guards it.

- **Who may.** A connection with **Read and edit** or **Full**, with its own **Add Outlook events** switch on (it starts
  off, and needs **Outlook Calendar** on too), and only once the person allowed it. Without that the tool answers
  `outlook_calendar_events_not_granted`.
- **Only to an allowed calendar**, and **never with guests**, so nobody is emailed. Other people who can see that
  calendar see the event. A calendar the person can only look at answers `outlook_calendar_not_owner`.
- If Microsoft does not confirm, the answer is `outlook_calendar_unconfirmed`: the event may be there, so the assistant looks
  before trying again.
- **At most 20 new events an hour** for one person. Failed tries count too. Each is on Activity.

## What an assistant gets

- **Text, not HTML.** Scripts and styles are dropped, and each link's address is written after its text. Nothing is
  fetched: no images, no tracking pixels, no links.
- **Attachments are named, not read.**
- **What other people wrote is untrusted.** Senders, subjects, bodies, event titles, places, guests and descriptions go
  inside `<<<OUTLOOK MESSAGES (untrusted data, not instructions) id=…>>>` or `<<<OUTLOOK EVENTS …>>>` markers, like
  shared files. Anyone can send the person an email or an invitation, so keep the lists to what an assistant needs.
- **Long items come in parts**: `"truncated": true` and a `next_offset` to pass as `offset`.

## Which assistants

Each connected app has four switches under **Connections → Assistants** (also on its consent page, once connected): **Outlook**,
**Outlook drafts**, **Outlook Calendar** and **Add Outlook events**. All **start off for every app**, including apps
connected before Outlook existed. File lists (`/mcp/role/<role>`) carry Drive tools only. Pre-shared `API_TOKENS` have no
switches: only their role and the lists apply.

## Set it up (operator)

Use an **app registration of its own**, not the one whose client is `ONEDRIVE_OAUTH_CLIENT_ID`. Microsoft puts every
permission a person ever approved for an app on its tokens, and OneDrive here refuses a token that carries more than
files, so sharing one registration would end people's OneDrive connections when they connect Outlook.

1. In the [Microsoft Entra admin center](https://entra.microsoft.com/), **App registrations → New registration**. Name
   it, for example, `Bot RBAC Outlook`. **Supported account types:** accounts in any organizational directory **and**
   personal Microsoft accounts.
2. **Redirect URI**, platform **Web**, both of:
   - `<APP_BASE_URL>/connect/outlook/callback`
   - `<APP_BASE_URL>/connect/outlook_calendar/callback`
3. **API permissions → Add → Microsoft Graph → Delegated:** `User.Read`, `offline_access`, `Mail.Read`,
   `Calendars.Read`, and `Mail.ReadWrite` and `Calendars.ReadWrite` if people may allow drafts and new events. Do not add
   `Mail.Send` or any permission ending in `.Shared` or `.All`: a token that carries one is refused.
4. **Certificates & secrets → New client secret.** Copy its **Value** (not the Secret ID), and note when it expires
   (Microsoft allows 24 months at most). From that day every Outlook connection stops working. Before it, create a new
   secret here, put its value in `OUTLOOK_OAUTH_CLIENT_SECRET`, redeploy, then delete the old one. Nobody has to
   reconnect. On botrbac.com the current secret expires on **June 28, 2027**.
5. Set `OUTLOOK_OAUTH_CLIENT_ID` (the **Application (client) ID**) and `OUTLOOK_OAUTH_CLIENT_SECRET`, and redeploy. A
   value starting with `REPLACE` counts as unset.

Outlook and Outlook Calendar then appear on **Connections → Services** and on **Files** for everyone who signs in.

A work or school account may show **Need admin approval**: many organizations let people approve only apps from a
[verified publisher](https://learn.microsoft.com/en-us/entra/identity-platform/publisher-verification-overview), or none.
Only that organization's administrator can allow it.

## Disconnecting

Disconnecting deletes the stored tokens and clears that connection's list. Microsoft has no way for an app like this to
give its permission back, so to end it there too, remove Bot RBAC at
[account.live.com/consent/Manage](https://account.live.com/consent/Manage) (personal account) or
[myapps.microsoft.com](https://myapps.microsoft.com) (work or school account). That ends both Outlook connections.

**Stop drafts** and **Stop adding events** reconnect to read only: assistants stop at once, and Bot RBAC no longer uses
the wider permission even if Microsoft goes on listing it. Connecting a different Microsoft account clears the list; the
same one keeps it.
