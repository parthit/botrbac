# Security

On this page: [Threat model](#threat-model-in-one-page) ·
[Data and permissions at a glance](#data-and-permissions-at-a-glance) ·
[How to cut access off](#how-to-cut-access-off) · [Assurance](#assurance). Every rule behind it, with the reasons, is in
[security-details.md](security-details.md).

**In short, for an IT review** (each line links to the detail):

- **Google access:** sign-in asks only for `openid email`; Drive access is `drive.file`, which reaches
  only the files a person picks, never the rest of their Drive ([at a glance](#data-and-permissions-at-a-glance)).
- **What the server can read,** service by service, in plain words: [what we can read](https://botrbac.com/docs/what-we-can-read). Your own copy has the
  same page at `/docs/what-we-can-read`.
- **What is stored:** the allowed list, connected assistants, Activity, and the service sign-ins,
  encrypted with `ENCRYPTION_KEY`. Assistant tokens are kept only as hashes ([stored secrets](security-details.md#stored-secrets), [tokens](security-details.md#tokens)).
- **Who can read files:** the assistant you connected, for files on your list, and whoever runs the
  server, which holds the keys. On your own copy that is you ([threat model](#threat-model-in-one-page)).
- **Cutting it off:** Remove a file and the next call is refused within about 2 seconds; Disconnect ends
  an assistant ([how](#how-to-cut-access-off)).
- **Record:** decisions, allowed or refused, go to the Activity log. The same read or refusal again within an hour
  counts once.
- **Assurance:** no external audit yet; the tests run in CI, and the maintainer's self-reviews are
  published ([assurance](#assurance)).

Every file an assistant asks for has to get past two walls: Google enforces the first, and Bot RBAC
the second ([details](security-details.md#two-walls)). Before either, the assistant's level must allow the tool at all.

```mermaid
flowchart LR
    ask["Assistant calls a tool<br/>on a file"] --> role{"Does its level<br/>allow this tool?"}
    role -- "no" --> denied["Permission denied"]
    role -- "yes" --> w1{"Wall 1, Google:<br/>did the person pick it<br/>(drive.file)?"}
    w1 -- "no" --> ask_link["Refused: access_required,<br/>with an approval link<br/>for the person"]
    w1 -- "yes" --> w2{"Wall 2, Bot RBAC:<br/>is it, or a folder above it,<br/>on the allowed list?"}
    w2 -- "no" --> ask_link
    w2 -- "yes" --> ok["Done as the person"]
```

Decisions, allowed or refused, are written to the Activity log (the same read or refusal again within an hour counts once).

## Threat model in one page

**What is protected:** the files, pages and accounts a person connected, and the tokens that reach
them. An assistant should get the items its person allowed, at the level they chose, and nothing else.

**The two enforcement points.** Both run on every tool call, before anything is fetched.

1. The **role check**: an app or named role can call only the tools its level allows
   ([How the restriction works](security-details.md#how-the-restriction-works), [file lists](security-details.md#named-roles)).
2. The **allowlist check**: the item, or a folder above it, must be on the person's list, and
   not [kept out](security-details.md#what-an-assistant-can-reach) of that folder. It is
   looked up fresh and fails closed ([two walls](security-details.md#two-walls)). For Drive, Google is a wall in front
   of both: the server's token only opens files the person picked.

**Who it defends against**

| Attacker | What stops them |
| --- | --- |
| An assistant that misbehaves or was steered by a document | The two checks above. No tool moves or shares a file or deletes it for good. A refusal becomes a request the person decides ([prompt injection](security-details.md#prompt-injection)) |
| Another user of the same server | Each person's records sit under their own key prefix, and records that decide access are signed, so one cannot be copied to another person ([signed records](security-details.md#signed-records), [architecture](architecture.md#data-model)). Paired people see only a separate Sharing list ([requests between people](security-details.md#requests-between-people)), and a question or answer goes only when a person sends it ([Ask](security-details.md#ask)) |
| A manager or member of an [organization](organizations.md) | One check on every page, filter and export: you, and those below you. An id out of sight looks like one that never was. The tree is one signed record, changed only by an admin above, and each look is written down for the person seen ([organizations](security-details.md#organizations)) |
| Someone you handed a task to | Their one assistant opens only the named files, looked up again on each call, until the work is back, the time is up or either of you stops it ([handoffs](handoffs.md#what-ends-it)). Code that comes back is read as if an enemy wrote it, and changes your folder only after your yes ([handoffs of code](security-details.md#handoffs-of-code)) |
| An attacker on the network or another website | HTTPS with HSTS, a strict Content-Security-Policy, CSRF tokens on every form, exact OAuth redirect matching with PKCE ([security headers](security-details.md#security-headers), [OAuth for assistants](security-details.md#oauth-for-assistants)) |
| Someone holding a leaked assistant token | The token carries one app's access level and that person's list and is stored only as a hash. An OAuth token expires and is ended by Disconnect ([tokens](security-details.md#tokens)). A leaked Drive token opens only picked files ([stored secrets](security-details.md#stored-secrets)) |
| Someone who can write to the store but has no `ENCRYPTION_KEY` | A record that fails its signature reads as missing, and missing never means allowed ([signed records](security-details.md#signed-records)) |

**What it does not protect against**

- **Whoever operates the server.** They hold `ENCRYPTION_KEY` and can read every item a person
  connected: for Drive, the picked files and no more ([stored secrets](security-details.md#stored-secrets)). They can
  read what is stored encrypted too, such as messages, tasks and Vault values: encryption protects a stolen database, not
  against the server that has the key. The one exception is a handoff labelled
  **Sealed: only their computer can open it** ([sealed handoffs](security-details.md#sealed-handoffs)). On botrbac.com that is the maintainer. Run your own copy to be the operator.
- **Prompt injection inside allowed files.** A document on the list can still tell an assistant
  what to do with the other allowed files, or have it [pass one](mailbox.md#passing-a-file) to another of that
  person's assistants, which may be on a narrower file list. Read only access limits the damage; nothing removes it
  ([prompt injection](security-details.md#prompt-injection)).
- **What an assistant reaches outside Bot RBAC.** A question from a paired person ([Ask](sharing.md#ask)) is
  limited to one file list here. The assistant's other connectors and its memory are not, so read an answer
  before you send it.
- **Whole-account scope on OneDrive, X, Gmail, Google Calendar and Outlook.** The permissions Microsoft, X and Google
  (for Gmail and Calendar) give the server reach the whole account, so there the allowlist is the only wall
  ([OneDrive](security-details.md#onedrive), [X](security-details.md#x-twitter), [Gmail](security-details.md#gmail),
  [Google Calendar](security-details.md#google-calendar), [Outlook](security-details.md#outlook)). Notion is in between
  ([Notion](security-details.md#notion)).
- **Secret files on your computer, under a tool role.** A role says which tools run, not which files they open, so an agent
  that may read can open `.env`. Only the experimental sandbox hides such files by itself
  ([where it applies](terminal.md#secret-files)).
- **What another person's agent does with what it read.** A [handoff](handoffs.md) (Experimental) opens the named files to one
  assistant until it ends. What was read cannot be taken back, and that assistant may have other things connected, like
  email. **Isolated** keeps that
  person's other connections, files, shell and logins out of the run. Text can still leave through the agent's own model service
  and through messages. It is the word of the other person's computer, not something we checked.
  With **Run freely**, [each person chooses](handoffs.md#run-freely) whether only an isolated run of their own goes on without them.
- **A key hidden on purpose.** What goes to another person is checked for known kinds of keys and passwords. The check is for
  accidents ([what it finds](security-details.md#secrets-in-what-is-handed-over)).
- **What an agent on your computer reaches around the gateway.** A server at a local address answers any program there
  ([Croncierge](croncierge.md#what-the-gateway-cannot-hold)).
- **The owner of the computer, for Terminal.** The `botrbac` CLI limits agents, not the person
  who can edit its files ([Terminal](security-details.md#terminal)).

## Data and permissions at a glance

For anyone deciding whether to use it at work. Every service is optional except Google sign-in, and
only the person who connects a service gives it any access.

**What each connection may reach.** "Whole account" means the service gives the server more than the
allowed list, so Bot RBAC's list is the only limit there.

| Connection | Permission it asks for, and why | What the service lets the server reach |
| --- | --- | --- |
| Google sign-in | `openid`, `email`: to know who you are | Your address, nothing in Drive |
| Google Drive | `drive.file`: to open the files you pick in Google's file picker | Only files you picked, and files the app created. Google enforces this ([two walls](security-details.md#two-walls)) |
| Notion (beta) | Notion's own screen, where you pick the pages to share | Only the pages you shared on that screen |
| OneDrive (beta) | `Files.ReadWrite`, `User.Read`, `offline_access` (or `Files.Read` with **Connect for reading only**): Microsoft has no per-file permission for personal accounts | Whole OneDrive ([onedrive.md](onedrive.md)) |
| Gmail (experimental) | `gmail.readonly`, plus `gmail.compose` only if you allow drafts: Google has no per-label permission | Whole mailbox ([gmail.md](gmail.md)). Nothing sends mail |
| Google Calendar (experimental) | `calendar.events.readonly`, `calendar.calendarlist.readonly`, `openid`, `email`, plus `calendar.events.owned` only if you let assistants add events: Google has no per-calendar permission | The events of all your calendars ([google-calendar.md](google-calendar.md)). Nothing invites, changes or deletes |
| Outlook (experimental) | `Mail.Read`, `User.Read`, `offline_access`; `Mail.ReadWrite` instead only if you allow drafts: Microsoft has no per-folder permission | Whole mailbox ([outlook.md](outlook.md)). Nothing sends mail, and Bot RBAC never asks for `Mail.Send` |
| Outlook Calendar (experimental) | `Calendars.Read`, `User.Read`, `offline_access`; `Calendars.ReadWrite` instead only if you allow adding events | Every calendar ([outlook.md](outlook.md#calendar)). Nothing changes or deletes events, or invites anyone |
| Keys (experimental, off unless the server turns it on) | none: you paste an API key and the base URL it is for | Whatever that key can do at that API ([keys.md](keys.md)). Bot RBAC's limits are the only check on assistants, and nothing limits the server |
| X (experimental) | `tweet.read`, `users.read`, `list.read`, `follows.read`, `offline.access`; posting scopes only if the server enables posting | All posts, accounts and lists your account can see, no direct messages ([twitter.md](twitter.md)) |

**What the server stores.** In its database (Upstash Redis or Postgres, chosen by whoever runs it):

- Your email address, and the Google account it is tied to.
- For each service you connect, its sign-in (refresh token), **encrypted** with the server's
  `ENCRYPTION_KEY` ([stored secrets](security-details.md#stored-secrets)).
- Your allowed list (the id, name and type of each file, page, label, mail folder and calendar), connected assistants (their name, role, and a hash of
  their token, never the token), and open access requests (kept 7 days).
- Your Activity list: the last 500 reads and refusals and the last 500 changes, as ids, decisions and the names of some items. Never file contents or search text.
- If you use the Terminal: each computer's tool calls (tool names, decisions and outcomes, the working folder and its
  git repository, branch and commit; command lines and prompts only if you turn on **Record commands**,
  **encrypted**), kept 180 days or 20,000 rows, whichever comes first
  (`TERMINAL_ACTIVITY_DAYS`, `TERMINAL_ACTIVITY_MAX_ROWS`).
- If you use the Vault: each item's name and description, its value **encrypted** with a key derived
  from `ENCRYPTION_KEY` for the Vault alone, and the last 1000 values handed out and 1000 other requests (who, which item,
  the reason given; never the value). A value with an end date or a read limit is erased when it runs
  out ([vault.md](vault.md#how-a-value-is-stored)).
- Mailbox messages with the files attached to them, and requests between paired people, their text and files
  **encrypted**, kept up to 14 days, only if you use those features. The ids of files a message names are kept as long, not
  encrypted. Shared notes last at most 30 days, and plans
  30 days after they were started.
- If you join an [organization](organizations.md): its tree (email addresses, titles), what the connections you
  assigned did (action, kind of item, decision, time) and who looked at it, kept 90 days, or 30 after you leave.
  File names and email subjects only while the organization shows them, **encrypted**.
- If your assistants share tasks: the title, details, notes and result, **encrypted**, and who added, holds or finished
  each, not encrypted. Finished or not, a task goes once nobody changed it for 30 days, unless an unfinished task
  still needs it ([tasks.md](tasks.md)).
- Handoffs (Experimental between people): the title, brief, file names, messages, questions and result, **encrypted**, and who it is from and to. Code that
  is handed over is **encrypted** too; sealed code is closed to the server. All of it goes 60 days after it was written, the messages
  with the next daily clean-up; code and new files go as soon as it is over,
  except code you accepted on the page, which stays until your computer has it, at most 7 days
  ([handoffs.md](handoffs.md)).
- A task list shared with another person (Experimental): the tasks, notes, results, both people's folder and limits, and what each
  task opened, **encrypted**. Our server can open it. Gone when you end the pairing, when a new list starts or 30 days after it ended
  ([handoffs.md](handoffs.md#a-shared-task-list)).
- Alarms and watches (Experimental) your assistants set: the note, **encrypted**, and the time or the id of the watched item, not
  encrypted ([alarms.md](alarms.md)).
- Events an assistant may wait for: which kind, an id and the time, for 7 days, never a name or text. If an app has them
  sent to a web address, that address and an **encrypted** secret ([events.md](events.md)).
- If you set limits: how much was used of each, until 30 days after the limit ends. A limit without an end keeps its count until
  you change or remove it; then the count goes within a day ([limits.md](limits.md)).
- If you use Keys: the API keys you save, **encrypted** the same way as Vault items, and the endpoints and notes
  your assistants save about them ([keys.md](keys.md)).
- If you turn on push notifications: the address and keys your browser gives for them.

When an assistant **reads** a file, its contents pass through the server to that assistant and are not saved. The
server holds a file only when it is handed one: a file a paired person sends you (encrypted, for `DROP_HOLD_HOURS`:
24 by default, 168 at most), a message attachment (encrypted, as long as the message) and a large upload in progress
(15 minutes; not encrypted by Bot RBAC when it goes straight to Vercel Blob).

**Where data goes.** From the service (Google, Notion, Microsoft, X) to the server, and from the server
only to the assistant you connected, for items on your list. What the assistant does with it is covered
by that assistant's own terms. Whoever runs the server can read what you allowed: on botrbac.com that is
the maintainer, on your own copy it is you ([what it does not protect against](#threat-model-in-one-page)).

### How to cut access off

| To stop… | Do this |
| --- | --- |
| One assistant | Dashboard: **Connections → Assistants → Disconnect** (its tokens are deleted at once) |
| Every assistant at once | **Connections → Assistants → Disconnect all assistants** |
| Access to one file | **Files → Allowed → Remove**. The next call is refused within about 2 seconds |
| A service (Drive, Notion, OneDrive, Gmail, Google Calendar, Outlook, X) | **Connections → Services → Disconnect**: deletes the stored token and asks the service to revoke it (Microsoft has no way to ask) |
| Everything, even if the server is gone | Remove Bot RBAC at each service: Google at [myaccount.google.com/permissions](https://myaccount.google.com/permissions) (Drive, Gmail and Google Calendar), Notion under Settings → Connections, Microsoft and X as in [operations.md](operations.md#the-hosted-instance-botrbaccom). The tokens the server holds stop working |
| A person on your own copy | Take their address out of `ALLOWED_EMAILS` and redeploy, then **Reset** it on `/admin` ([teams.md](teams.md#remove-a-person)) |
| Every browser you are signed in with | **Settings → Sign out everywhere** |
| Your whole account | **Settings → Delete my account**: ends all of the above and deletes what is stored for you |

### Deleting an account

Deleting an account, whether its person does it or the admin with **Reset**, runs one routine. It ends
the sessions, assistants, terminals and service connections, then deletes every record kept for that
address, the account's link in other people's pairings, and its tie to a Google account last. If a step
fails the page says so, and running it again goes on where it stopped. Until it is done it remembers which
services did not confirm that access ended, so the last page still names them. Records are matched by the
whole address: `x|eve@example.com` and `x#eve@example.com` are not `eve@example.com`. A test fails when a new kind of
record is added to the store and that routine does not know it. What stays: lines in other people's Activity,
files they saved, a digest of the address on the count of Blob uploads until it expires, and backups the
operator made. The privacy policy at `/privacy` on each server is the full statement for that server.

## Assurance

No external security audit or penetration test of Bot RBAC has been done yet. What exists: the test
suite (it runs in CI with lint, a type check and a dependency audit), and self-reviews the
maintainer ran with AI coding agents, in [audits/](audits/README.md). Those are not independent
audits; that page says what they exercised and what they did not. If you review the code or the
hosted site yourself, findings are welcome: [SECURITY.md](../SECURITY.md) says how to report them.
