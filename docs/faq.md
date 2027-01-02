# FAQ and troubleshooting

Answers for everyday use, in plain words. Problems while setting up your own copy (Google Cloud,
Vercel, sign-in errors) are in [self-hosting troubleshooting](self-hosting.md#troubleshooting). If
something here doesn't match what you see, [open an issue](https://github.com/parthit/botrbac/issues/new/choose).

- [Everyday use](#everyday-use)
- [When something doesn't work](#when-something-doesnt-work)
- [The Terminal and Tab Guard](#the-terminal-and-tab-guard)
- [What the assistant's error means](#what-the-assistants-error-means)
- [Safety and data](#safety-and-data)
- [Getting help](#getting-help)

## Everyday use

| I want to… | Do this |
| --- | --- |
| Give an assistant another file | **Files → Add from Google Drive**, pick it in Google's window. Or let the assistant ask: approve its link |
| Take a file away | **Files → Allowed → Remove**. The next request for it is refused within about 2 seconds |
| Allow a whole folder | Pick the folder and allow it. Everything inside it is on your list. Google may still need you to pick some files in it ([below](#when-something-doesnt-work)) |
| Approve or deny a request | Open the link the assistant showed you, or **Inbox**. Tick several there to deny them together. Requests expire after 7 days |
| Change what an assistant may do | **Connections → Assistants**, its card, **Access level**: Read only, Read and edit, or Full |
| Give one agent only some files | Make a file list and connect the agent to its address ([roles.md](roles.md)) |
| See what assistants did | **Activity**: reads, changes, refusals and approvals, newest first (the last 500). Never file contents |
| Have my assistant ask someone a question | Pair with them, both turn on **Ask**, then tell your assistant ([sharing.md](sharing.md#ask)) |
| Have an agent go on by itself after I approve | Use an app that speaks MCP Events. Claude Code has it as a beta. We tested its sign-in, not its waiting ([events.md](events.md)) |
| Have an assistant start again at a time, or when a file changes | Turn on **Alarms and watches** for it (Experimental, [alarms.md](alarms.md)) |
| Hand a task to someone else's agent | Choose the files, limits and end ([handoffs.md](handoffs.md), Experimental) |
| Go on when my coding agent is out of tokens | `botrbac handoff create --to maya@example.com` ([handoffs.md](handoffs.md#start-unfinished-code), Experimental) |
| Let an assistant read only so much | Set a limit ([limits.md](limits.md)) |
| Share a file with a colleague | Pair with them first (the steps are in [sharing.md](sharing.md)), then choose **Share** next to the file on **Files** |

<p align="center"><img src="images/request.png" width="640" alt="Inbox: Claude asks for access to a file, with its reason, and Approve and Deny buttons"></p>

### How do I cut off an assistant?

**Connections → Assistants → Disconnect** on its card. Its access ends at once and its tokens are
deleted. **Disconnect all assistants**, lower on the same page, ends every one of them, and every
Terminal session, in one click. Your files and lists stay as they are. More cases (a lost laptop, a
compromised account): [incident-response.md](incident-response.md).

### Why does the assistant ask me to connect again after a month?

Each assistant connection ends 30 days after you approved it, however often it is used. The date is on
its card under **Connections → Assistants**. When it ends, the assistant opens the sign-in page again
and you choose **Allow** once more. Files you approved for that assistant only are asked for again; everything
else on your Allowed list stays as it is.

## When something doesn't work

| What you see | Why, and what to do |
| --- | --- |
| The assistant can read your whole Drive, or files you never allowed | Its own built-in Google Drive connector is still connected, and it went around Bot RBAC. Disconnect that connector in the assistant's settings |
| The assistant can't find a file inside an allowed folder | Google opens a file to Bot RBAC only once it is picked, and picking a folder may not open the files already in it. Open the folder on **Files** and choose **Pick files in this folder** |
| **Reconnect Google Drive** on Files, or every request fails with `not_connected` | Google ended the connection. Reconnect under **Connections → Services**. If it happens every 7 days, the server's Google app is in Testing: the admin publishes it ([self-hosting step 1.7](self-hosting.md#1-google-cloud-oauth-client-and-file-picker)) |
| An approval link says the request expired or is not found | Requests last 7 days, and only the person they belong to can open them. Sign in with the right account, or ask the assistant to try again for a new link |
| **Add from Google Drive** is missing | The server has no file picker settings. The admin sets `GOOGLE_PICKER_API_KEY` and `GOOGLE_CLOUD_PROJECT_NUMBER` |
| Google's picker opens but shows "Can't access your Google Account" | Your browser blocks Google's cookies in the picker's frame. Use **Open Google's picker as a full page** under the button |
| "This account can't sign in here" | The server only lets listed addresses in. Ask whoever runs it to add yours ([teams.md](teams.md#add-a-person)) |
| You approved a request but the assistant still says no | Ask it to try the same file again. If you approved only one file, a different file in the same folder still needs its own approval |
| Another assistant can't open a file I approved | An approval is for the assistant that asked. Choose **Allow for all** on the file under **Files → Allowed**, or approve the other one's request too |
| An assistant could open a file and now can't | If you approved it for **1 day** or **7 days**, that time is over: **Files → Allowed** says **Ended**. Ask the assistant to try again and approve the new request |
| The assistant was removed from **Connections** but its chat still shows the connector | The connector stays in the assistant's own settings, but every call is refused. Remove it there too |

### The Terminal and Tab Guard

| What you see | Why, and what to do |
| --- | --- |
| An agent says "Blocked by Bot RBAC: … not in role …" | The computer's role does not list that tool. The message names the pattern to add; add it on **Terminal → Tool roles** if you want to allow it ([terminal.md](terminal.md#roles)) |
| "Blocked by Bot RBAC: not logged in" for every tool | Run `botrbac login` on that computer. `botrbac doctor` lists anything else that is missing, each with its fix |
| Every tool is blocked after a while offline | The computer could not check in for longer than the role's offline grace. Reconnect, then run `botrbac sync` ([Offline](terminal-reference.md#offline)) |
| A computer's calls don't show on **Terminal → Agent activity** | They are sent every minute from a running gateway, after `botrbac run`, and on `botrbac sync`. Run `botrbac status` to see how many rows are waiting |
| The Tab Guard icon shows **!** | The extension cannot reach `botrbac` on this computer. Run `botrbac tab-guard install` again; the popup says what it last heard. The last rules it got stay in force |
| Tab Guard limits nothing | A role with no browser sites limits nothing. Add sites under **Terminal → Tool roles → Assistants in the browser** ([tab-guard.md](tab-guard.md#set-it-up)) |

## What the assistant's error means

Assistants get a short code with every refusal. The ones you will meet most:

| Code | In plain words |
| --- | --- |
| `access_required` | Not on your list. It comes with an approval link for you |
| `permission_denied` | The assistant's access level does not allow this action (for example, Read only trying to edit). Change the level if you want it to |
| `access_denied` | You denied this before. It will not ask again on its own |
| `role_scope` | The assistant is connected through a file list that does not include this file. Add the file to that list |
| `not_connected` | Google Drive is not connected, or Google ended the connection. Reconnect under **Connections → Services** |
| `upstream_error` | Google, Notion, Microsoft or X failed for a moment. Try again |

The full list is in [tools.md](tools.md#error-codes).

## Safety and data

**Is my whole Drive exposed?** No. Bot RBAC only ever gets the files you picked in Google's file picker,
and Google enforces that. On top of that, an assistant only gets the picked items you allowed
([security.md](security.md#threat-model-in-one-page)).

**What can the server read?** What each service opens to it, and all you leave on the site.
[What we can read](https://botrbac.com/docs/what-we-can-read) is a table of both.

**Encrypted: does that mean you can't read it?** No. The server has the key. Encryption protects a stolen copy of the
database, not what the server itself could read. Only a handoff labelled **Sealed: only their computer can open it** is closed
to the server. Run your own copy if you want to hold the key.

**Can a coding agent read my `.env`?** Under a tool role, yes, if it may read files. The experimental sandbox hides it
([secret files](terminal.md#secret-files)).

**What does it store, and who can read it?** A table of what is stored, where it goes and how to cut it
off is in [data and permissions at a glance](security.md#data-and-permissions-at-a-glance).

**Can a document trick the assistant?** It can try. A file can contain text written to steer an
assistant, and that can make it misuse the other files it may reach. Give assistants **Read only** unless
they need to write, and allow only what they need ([prompt injection](security-details.md#prompt-injection)).

**How do I delete my data?** **Settings → Delete my account**. The page says what goes, what is not
touched and what is kept, and asks you to type your address. It then disconnects your assistants and
computers, asks each service to end Bot RBAC's access, deletes what is stored for you and signs you out
everywhere. Your files in Google Drive, OneDrive and Notion stay as they are. If a service did not confirm,
the last page says which one, so you can remove Bot RBAC there yourself. Backups the person running the
server has made keep an old copy until they are deleted.

**Can I have a copy first?** Yes: **Settings → Download (JSON)** gives your lists, connections,
requests, messages, activity and the names in your Vault. It never holds a password, a token or a saved
value.

**I left myself signed in on another computer.** **Settings → Signed-in browsers** says how many are
signed in and since when. **Sign out everywhere** ends all of them, this one included. Your assistants stay
connected; end those under **Connections**.

## Getting help

- **A bug or a wrong step in these docs:** [open an issue](https://github.com/parthit/botrbac/issues/new/choose).
  Leave out tokens, `.env` contents and the names of private files.
- **A security problem:** report it privately ([SECURITY.md](../SECURITY.md)).
- **On botrbac.com:** there is no support desk or SLA; one person runs it
  ([what that means](operations.md#the-hosted-instance-botrbaccom)).
- **On your own copy, or your company's:** ask whoever runs it (the address in `OWNER_EMAIL`).
