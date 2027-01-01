# Organizations

People in a reporting tree, where each person can see what the people below them, and those people's
assistants and computers, did. It shows activity, never files. Someone who joins none sees no difference.

On this page: [Set one up](#set-one-up) · [Who sees what](#who-sees-what) · [Joining and leaving](#joining-and-leaving) ·
[Changing the tree](#changing-the-tree) · [How long it is kept](#how-long-it-is-kept) ·
[Limits](#limits) · [For whoever runs the server](#for-whoever-runs-the-server)

This is not the same as running one copy for a team: who may sign in is [teams.md](teams.md).

## Set one up

1. **Settings → Organizations → Create.** You are at the top. Give yourself any title.
2. Under **People**, invite someone by email address: choose who they report to, a title in your own words, and whether they
   are an admin. The invite is in their Inbox once they sign in, and lasts 7 days. No email is sent, so tell them, or send
   them the link beside the invite.
3. They read who will see what, and choose **Join** or **Don't join**.
4. Each person opens **You** and assigns the assistants and computers that count for this organization. Nothing is assigned
   by itself.

<p align="center"><img src="images/org-people.png" width="700" alt="The People page of an organization: a tree of people with titles, their assistants and computers under them, each with a status and when it was last active, and a form to invite someone"></p>

## Who sees what

| You see | You never see |
| --- | --- |
| Everyone below you, at any depth: their place, title, status and when they were last active | Anyone above you (apart from their address and title), beside you, or in another organization |
| The assistants and computers those people assigned | Connections they did not assign |
| Each action: who or which assistant, what, the kind of item, allowed, denied or failed, and when | File contents, emails, messages, commands, prompts, search text, Vault values, tokens |
| Changes people made in the organization, and whose activity they looked at | Their own Activity page, Inbox, Files or anything else of theirs |

- **Names are hidden.** A file is shown as `File 3fa9c2e1`. The code is the same for the same file of the same person, and
  means nothing elsewhere: the same file has another code for someone else, and a new one each time names are turned on or off. The person at the top can turn on **File names and
  email subjects** under Settings. Everyone is told. It counts from then on; earlier names stay hidden, and turning it off
  hides them all again. Names of Vault items, calendar events, Mailbox messages and files another person shared are never shown.
- **Seeing is all it is.** Nobody can use an assistant, open a file or approve a request of someone below them.
- **Assistants see none of it.** No MCP tool reads an organization or changes one.
- **You can see who can see you**, and who looked at or exported your activity, under **You**. Each look, the tree included,
  is written down before anything is shown. After you leave, that page stays until your activity is deleted.
- **Filters and CSV.** The feed filters by person, assistant or computer, action, outcome and day, and exports what the filter
  shows. Where one request would read too much, the page offers **Older** and the file says that there is more.

<p align="center"><img src="images/org-activity.png" width="700" alt="The Activity page: filters for person, assistant or computer, action, outcome and dates, and a table of who did what on which item, whether it was allowed, and when"></p>

## Joining and leaving

- Nobody is added without choosing **Join**. If anything the invite says changes while you read it, you are asked to read
  it again.
- Only what an assigned connection does after you assign it is recorded. One connection counts for one organization at a time.
- Remove a connection, leave, or be removed, and nothing new is recorded from that moment.
- If someone new is put above you, your Inbox says so. They also see your past activity in the organization.
- After you leave, your past activity stays with whoever is above your old place. If someone new is put there, they see it
  too, and **You** lists them, but you get no message.
- Someone who chose **Don't join** cannot be invited by the same person again for 30 days.

<p align="center"><img src="images/org-invite.png" width="700" alt="The invite page: who will see your activity, what they will see, how long it is kept, and the buttons Join and Don’t join"></p>

## Changing the tree

- An **admin** can invite, move, retitle and remove people below them. Nobody can change their own place, or anyone above or
  beside them. Someone who is not an admin only sees.
- A move takes everyone under that person along. Who can see them changes with the next page anyone opens.
- When someone leaves or is removed, their reports move up to the next manager.
- There is always one person at the top, who is an admin. To leave, they first **hand over** the top place to someone and
  then report to them, or delete the organization. If they delete their account, the place goes to the
  person directly under them who joined first, an admin if there is one.
- Two changes at the same moment cannot make a loop: each is checked against what is stored when it is saved.

## How long it is kept

| What | How long |
| --- | --- |
| Activity | 90 days, and for each person at most 5,000 reads, 5,000 changes, 5,000 refusals and 5,000 rows from computers |
| Who looked at it | 90 days, at most 1,000 looks and 1,000 exports per person |
| Activity of someone who left | 30 more days for the managers above them, then deleted |
| Your account is deleted | Deleted at once |
| The organization is deleted | Deleted at once, for everyone |

## Limits

- 250 people, 25 waiting invites per admin (250 in all), 50 assigned connections per person, 10 organizations per person, 40 invites a day.
- A computer reports its own activity. Its owner can hold rows back or change them before they are sent, so treat Terminal
  rows as the person's own account of what happened. Assistants' rows are written by the server.
- Beyond those numbers the oldest rows go first. The feed and the CSV then say whose, of which kind, and up to when; the notice can
  come a little after the first row goes, a day at most. Reads, changes, refusals and computers are
  kept apart, so many of one do not push out another.
- "Who looked" keeps the newest 1,000 looks and 1,000 exports, and does not say when older ones are gone.
- Whoever runs the server can read what it stores ([threat model](security.md#threat-model-in-one-page)).

## For whoever runs the server

- It needs `ENCRYPTION_KEY`. Without it, there are no organizations.
- Nothing has to be migrated. It adds records of its own ([data model](architecture.md#data-model)) and changes no other.
- **Going back to an older version** is safe: older code ignores these records and records nothing new. While it runs, nothing
  cleans them up, also when someone deletes their account. Upgrade again and they are used as before.
  Until then, do not delete the admin's account or change `ENCRYPTION_KEY`: the older version would delete every
  organization with the first, and leave them unreadable after the second.
- To remove the feature's data for good, delete the keys that start with `org:` and `oauth:org:` (under `sdm:`).
