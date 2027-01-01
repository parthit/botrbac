# Bot RBAC for a team

How to run one copy of Bot RBAC for several people, what each person controls, and what the admin does.
If you have not set up a copy yet, start with [self-hosting.md](self-hosting.md) and come back here at
[step 2](#what-the-admin-has-to-do).

**Checklist for a rollout** (each line links to its detail):

- [ ] The copy runs, with your address as `OWNER_EMAIL` ([step 1](#what-the-admin-has-to-do)).
- [ ] `ALLOWED_EMAILS` lists the team, and the copy was redeployed after ([step 2](#what-the-admin-has-to-do)).
- [ ] Google lets them in: **Internal** for one Workspace organization, otherwise External and published
      ([step 3](#what-the-admin-has-to-do)); your Workspace admin allows the app if third-party apps are restricted.
- [ ] Everyone has the address of your copy ([step 4](#what-the-admin-has-to-do)).
- [ ] If people use coding agents: each computer runs your copy's Terminal install command and gets a
      role ([terminal.md](terminal.md#set-up)).
- [ ] If people use an assistant's browser extension: your Chrome admin allows Tab Guard's fixed ID, and
      each person loads it ([tab-guard.md](tab-guard.md#rolling-it-out-to-a-team)).
- [ ] Logs are kept somewhere if you need a lasting record ([below](#common-questions)).
- [ ] Someone knows how to [remove a person](#remove-a-person) when they leave.

## How it works with more than one person

```mermaid
flowchart LR
    AD([Admin<br/>OWNER_EMAIL]) -->|ALLOWED_EMAILS:<br/>who may sign in| S
    subgraph S[Your copy of Bot RBAC]
      direction TB
      AA[Alex's assistants] --> AL[Alex's allowed list]
      BA[Blair's assistants] --> BL[Blair's allowed list]
    end
    AL -->|Alex's own Google sign-in| GA[(Alex's Drive)]
    BL -->|Blair's own Google sign-in| GB[(Blair's Drive)]
```

The admin decides who may sign in, and sees on `/admin` who has; the page shows no one's files or activity.

- **Each person is separate.** Everyone signs in with their own Google account, connects their own
  Drive, and ticks their own files. One person's assistants can only reach that person's list.
- **The admin page does not show anyone's files.** The admin is the address in `OWNER_EMAIL`. The admin
  page lists who has signed in and which assistants they connected, never their files, requests or
  activity. That is what the page shows, not a lock: whoever runs the server and holds its
  `ENCRYPTION_KEY` and store can reach the files each person allowed (never the rest of their Drive).
  Pick that person with care ([security-details.md](security-details.md#stored-secrets)).
- **There are no team-wide lists.** To let someone else's assistant use your file, pair with that
  person and share it from a separate list ([sharing.md](sharing.md), beta). Nothing is shared by
  default.
- **Access levels are for assistants, not people.** Each connected assistant gets **Read only**, **Read and
  edit** or **Full**, and a person can make [file lists](roles.md) to give one agent fewer
  files. Everyone who signs in is equal, apart from the admin page. To let managers see the activity of
  the people below them, those people can join an [organization](organizations.md).

| Word in the docs | What it means here |
| --- | --- |
| Admin, owner | The person whose address is `OWNER_EMAIL`. Runs the server and can open `/admin` |
| Person, user | Anyone who signs in. Has their own list and assistants |
| Access level | What one connected assistant may do: Read only (`viewer`), Read and edit (`editor`), Full (`admin`). The names in brackets are the ones `docs/tools.md` and `make_token.py` use |
| File list | Part of one person's list, for one agent ([roles.md](roles.md)) |
| Paired person | Someone you linked with on **Sharing**, so you can share items and send files ([sharing.md](sharing.md)) |

## What the admin has to do

1. **Set up the copy** ([self-hosting.md](self-hosting.md)), with your own address as `OWNER_EMAIL`.
2. **Decide who may sign in.** Set `ALLOWED_EMAILS` to the team's addresses, comma-separated, and redeploy.
   Leave it empty only if you mean any Google account your Google app lets through. `OWNER_EMAIL` is
   always allowed. `botrbac serve --check` warns when a server with a public address has it empty. On
   Vercel nothing warns you, so check that `ALLOWED_EMAILS` is listed under **Settings → Environment
   Variables**.
3. **Let Google allow those people** (one of these, in Google Cloud, on the OAuth consent screen):

   | Your situation | What to set | What it means |
   | --- | --- | --- |
   | Everyone is in one Google Workspace organization | **Audience: Internal** | Only your organization's accounts can sign in. No test-user list, and no 7-day sign-out |
   | Personal Gmail accounts, or several organizations | **Audience: External**, then **Publish app** | Anyone can reach Google's sign-in, so `ALLOWED_EMAILS` is what keeps others out. People see Google's "unverified app" warning until you [verify the app](maintainers/google-verification.md) |
   | Trying it with a few people first | **Audience: External**, app left in **Testing**, each address added as a **Test user** | Google ends every Drive connection after 7 days, and people must reconnect ([troubleshooting](self-hosting.md#troubleshooting)) |

   If your Google Workspace admin restricts third-party apps, they may also have to allow this app in the
   Google Admin console (**Security → API controls**) before people in your organization can connect
   Drive.
4. **Send people the address** of your copy. Each person signs in, connects Google Drive, picks their
   files and connects their assistants, following [Get started](../README.md#get-started-hosted) with
   your address in place of botrbac.com.
5. **Look at `/admin` now and then** (below).

## Add a person

1. Add their address to `ALLOWED_EMAILS` and redeploy (on Vercel: **Settings → Environment Variables**,
   then **Deployments → ⋯ → Redeploy**).
2. If your Google app is still in **Testing**, also add them as a **Test user** in Google Cloud.
3. Send them the address. Until they sign in, they are not listed on `/admin`.

People cannot be added from the website: the list lives in the server's settings, so only someone who
can change those settings (and redeploy) can change who signs in.

## Remove a person

For someone leaving the team, do both steps, in this order:

1. **Stop them signing in.** Take their address out of `ALLOWED_EMAILS` and redeploy (on Vercel:
   **Settings → Environment Variables**, edit `ALLOWED_EMAILS`, then **Deployments → Redeploy**; on your
   computer: edit `.env` and restart `botrbac serve`). From then on their dashboard session stops
   working, they cannot sign in again, and their assistants and Terminal sessions are refused.
2. **Cut every connection now.** On `/admin`, under **Google accounts**, pick their address and choose
   **Reset address** (tick the box first). That ends their sessions, disconnects their assistants and terminals, and revokes what they
   connected (Google Drive, Notion, X, Gmail and Google Calendar are asked to end the permission; OneDrive's and Outlook's tokens are
   deleted, since Microsoft has no revoke call). The page says if a service did not confirm. It then
   deletes what is stored for them: allowed files, sharing and pairings, requests, Mailbox, Vault, API keys,
   held files, Activity and settings.

If the page says something could not be deleted, choose **Reset address** again: it goes on where it
stopped. **Keep what is stored** is for the one other case, the same person moving to a new Google
account with the same address. Never tick it for someone who left: whoever signs in next with the address
gets their Vault and API keys.

What stays: lines in other people's Activity that mention them, files they sent that the other person
saved, and backups you made ([operations.md](operations.md#back-up-and-restore-the-store)). They can also
remove Bot RBAC from their own Google account
([how to cut access off](security.md#data-and-permissions-at-a-glance)). If `ALLOWED_EMAILS` is empty,
anyone your Google app lets through can sign in, so you cannot remove one person this way: set the list
first.

People can do the same for themselves: **Settings → Delete my account**, and **Download (JSON)** beside it
for a copy.

The admin's records are stored on their own, not under an address, so changing `OWNER_EMAIL` hands them (the
admin's lists, assistants and stored sign-ins) to the new address. Before you change it, the current admin
uses **Settings → Delete my account**, or hands over on purpose
([succession](operations.md#if-you-stop-running-it)).

## The admin page

Open `/admin` while signed in as `OWNER_EMAIL` (in the menu: **Manage people**). Nobody else can open it.

<p align="center"><img src="images/admin.png" width="700" alt="The People page: a table of everyone who has signed in, with their email, when they were first seen and their connected assistants (Claude and ChatGPT), then a Google accounts section with an address picker and a Reset address button"></p>

| Section | What it is for |
| --- | --- |
| **People** | Everyone who has signed in, when they were first seen, and their connected assistants. Accounts only: not their files, requests or activity |
| **Google accounts** | Each address stays tied to the Google account that first signed in with it. **Reset** one when the address moved to a new Google account, or when its person leaves ([above](#remove-a-person)): that signs it out everywhere, disconnects its assistants, terminals and services, and deletes what is stored for it ([details](self-hosting.md#upgrade-note-addresses-are-tied-to-google-accounts)) |
| **Notice to everyone** | A short message on every signed-in person's Overview and on the public `/status` page, for when something is wrong or planned |
| **Encryption key change** | Shown while `ENCRYPTION_KEY_PREVIOUS` is set: re-encrypts what is stored with the new key and says when the old one can go ([how](incident-response.md#replace-encryption_key)) |
| **Old full-Drive connections** | Shown while one is stored: revokes Drive connections from older versions that could reach a whole Drive |
| **Operations** | Totals for the last 24 hours across everyone: tool calls, refusals, failures, response times. No accounts or file names. What the numbers mean: [operations.md](operations.md#the-operations-numbers) |
| **Signed records** | Shown while `REQUIRE_SIGNED_RECORDS=0` is set: signs the records that decide access, so the setting can be removed ([security-details.md](security-details.md#signed-records)) |

## Common questions

**Can the admin see or approve other people's requests?** No. Each person's approval links go to that
person, and only they can open them.

**Can I use botrbac.com for my team?** Each person can sign in there on their own, and they will each
have a separate list, but there is no admin for you there: the maintainer runs it. To decide who may sign
in, hold the tokens yourself, or see the admin page, run your own copy.

**How long is activity kept? Is there a record for an audit?** Each person's Activity page keeps their
newest 500 reads and, on a list of its own, their newest 500 changes; Terminal activity is kept 180 days
(at most 20,000 rows). The admin page shows nobody's Activity. In an
[organization](organizations.md), managers see the activity of people who joined below them, for 90 days. The lasting record is the server's log:
one JSON line per decision, with accounts as a hash and never file contents or names
([security-details.md](security-details.md#security-notes)). To keep it, send the logs to a log store
([operations.md](operations.md#reading-the-log-on-vercel): a Vercel log drain, or the process's
output off Vercel).

**Does each person need their own Google Cloud project?** No. One OAuth client and one picker key serve
everyone on your copy. Each person still signs in to Google with their own account.

**Can several people share one assistant?** An assistant connection belongs to the person who approved
it and reaches only that person's list. Others connect their own.

**What does it cost?** The software is free (MIT). The hosting is not always: Vercel's free Hobby plan is
meant for personal, non-commercial use, so for a team at work check Vercel's terms and expect its paid
plan. Upstash's free plan is enough to start. Their limits are Bot RBAC's limits
([operations.md](operations.md#capacity-and-limits)).
