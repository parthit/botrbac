# OneDrive

**Status: beta.** Works and is tested against a fake Microsoft Graph; newer than the Drive core. Microsoft's permission covers the whole OneDrive, so Bot RBAC's list is the only check ([below](#how-access-works)). See the [maturity table](../README.md#how-mature-each-part-is).

OneDrive is an optional connection, next to Google Drive. Assistants can **read** the OneDrive files and
folders a person allows. Assistants whose role may edit (editor and admin) can also **add and change** files
inside them. No assistant can delete, move or share OneDrive items.

## How access works

Microsoft has no per-file permission for personal accounts, so Bot RBAC asks for `Files.ReadWrite`, which
lets the server read and change the person's whole OneDrive. What assistants may reach is held to **Bot
RBAC's OneDrive allowlist**: on **Files → OneDrive**, the person browses their drive and chooses
**Allow** on files and folders. Everything inside an allowed folder is included, like a file in an allowed
Drive folder. Reads and writes pass the same check. Everything allowed, from Google Drive, OneDrive and
Notion, is listed on **Files → Allowed**.

**Files → OneDrive** works like the Google Drive tab: each row has **Allow** or **Remove**, and ticking
several rows allows or removes them together (up to 50). **Files → Allowed** removes several too. One thing
differs from Google Drive: a file that is only allowed through its folder can't be kept out of it. Remove
the folder, from its own page or from inside it, and allow what should stay.

- The top of the drive can't be allowed, so the whole drive is never shared by one click.
- Shortcuts to other people's items ("Add to my files") are not listed, followed or written to.
- A file moved out of an allowed folder stops being reachable; so does everything in an allowed folder that
  is deleted.
- Disconnecting OneDrive deletes the token and clears the list. Connecting a different Microsoft account
  clears the list too.

Microsoft has no way for this kind of app to revoke a token. To remove the permission at Microsoft as well,
the person goes to account.live.com/consent/Manage (personal account) or myapps.microsoft.com (work or
school account). The dashboard says so when they disconnect.

### Connecting for reading only

**Connect OneDrive** asks for `Files.ReadWrite`. **Connect for reading only** (next to it on **Files →
OneDrive** and **Connections → Services**) asks only for `Files.Read`, `User.Read` and `offline_access`:
use it when assistants should only read, or when a school or work account lets people approve reading
but not editing. The Microsoft error page for "your organization has to approve" points to it. The choice
travels in the signed `state`. A connection made for reading only never writes, even if Microsoft's token
lists `Files.ReadWrite` (someone who approved editing once before), and no refresh turns writing on: only
connecting again with editing chosen and granted does. Switching either way on the same account keeps the
allowed list.

### Read only connections

Connections made before writing existed were granted `Files.Read`. They keep working for reading, and are
refreshed with the read scopes they were granted (a refresh can't ask for more than the person approved).
The write tools answer `onedrive_read_only` until the person chooses **Reconnect OneDrive** (shown on
**Files → OneDrive** and on its card under **Connections → Services**) and approves editing. Reconnecting the same account keeps the allowed list. A
connection where Microsoft granted only `Files.Read` (for example an organization that approved only reading)
is read-only the same way.

## Tools

Assistants see these as the Drive tools with `service="onedrive"`, for example `read_file(service="onedrive", …)`
([tools.md](tools.md#which-tools-are-listed)). The names below work too.

| Tool | Roles | What it does |
|---|---|---|
| `onedrive_list_folder(folder_id?)` | all | No folder: the allowed files and folders. A folder: its contents, when it is allowed or inside one |
| `onedrive_read_file(file_id)` | all | Text of an allowed file (same formats as `read_file`: Word, PDF, PowerPoint, Excel, RTF, text) |
| `onedrive_download_file(file_id, byte_offset?)` | all | Base64 of an allowed file, 1 MiB at a time |
| `onedrive_search(query, max_results?)` | all | Microsoft's search (names and content) inside each allowed folder; an allowed single file is matched by name. It says when an allowed folder had more than it read |
| `onedrive_create_folder(name, parent_id?)` | editor, admin | A new folder in an allowed folder (or one inside it) |
| `onedrive_upload_file(name, content_text \| content_base64, parent_id?)` | editor, admin | A new file there. The type comes from the extension. A taken name fails with `name_taken`; nothing is overwritten |
| `onedrive_start_upload(name, size, sha256, parent_id?, chunk_size?)` | editor, admin | A new file too big to pass inline, sent in pieces with `append_chunk` and written by `finish_upload` ([tools.md](tools.md#saving-files-an-assistant-made)). Same folder and name rules as `onedrive_upload_file`, checked at the start and again at the finish |
| `onedrive_update_file(file_id, content_text \| content_base64)` | editor, admin | Replace an allowed file's whole content. OneDrive keeps the earlier version in its version history |
| `onedrive_rename_file(file_id, new_name)` | editor, admin | Rename a file or folder inside an allowed folder. An item allowed directly keeps its name |

`parent_id` may be left out only when exactly one OneDrive folder is allowed. Content is capped at
`MAX_BYTES`. Names can't contain control characters or any of `" * : < > ? / \ | % #`, invisible formatting
characters (such as a right-to-left override, U+202E, which can make an `.exe` name look like a PDF) or
characters that look like `/` or `\` (`∕`, `／`, `⁄` and similar), and OneDrive's reserved names
(`CON`, `desktop.ini`, `~$…`, …) are refused. A replace or rename is conditional on the
version that was checked (`If-Match`), so a change made meanwhile answers `onedrive_changed` instead of
being written over.

The tools are registered only when OneDrive is configured on the server. An item that is not allowed and one
that does not exist get the same answer (below).

## Access requests

As with Google Drive, an assistant that is refused an item gets `access_required` with an approval link
(`"service": "onedrive"`), and `request_access(..., service="onedrive")` asks for an item by id or by
description. A request that names an item is answered on its approval page: the person allows the item or
the folder it is in (not the top of the drive, and nothing else), checked against OneDrive again when they
approve, and the assistant retries. It is for the assistant that asked, unless the person chooses **All your assistants**, and
lasts until they remove the item, unless they choose **1 day** or **7 days**. A request without an id is answered on **Files → OneDrive**, which
then shows **Allow** buttons that approve that request, and **Approve with this** on items already allowed
(or inside an allowed folder), which approves it without changing the list. `request_access` for an item
that is allowed or inside an allowed folder answers `already_allowed` and files nothing; that check asks
OneDrive. Requests are listed in the **Inbox** with the Drive ones, and a denial holds for 24 hours for that
item and assistant, until the person allows or removes it.

No OneDrive call is made when a refused tool call files a request, and a missing item files a request too,
so the answer still doesn't tell an assistant whether an item exists; `request_access` with an id also
answers a missing item and a not-allowed one the same way. The approval page looks the item up and offers
only Deny when it can't be found. A named assistant role gets no request (as for Drive): the plain
`onedrive_not_allowed` refusal. Without `APP_BASE_URL` there are no requests, and every refusal is
`onedrive_not_allowed`.

## Set it up (operator)

1. In [Microsoft Entra](https://entra.microsoft.com), open **Applications → App registrations → New
   registration**.
   - **Supported account types:** "Accounts in any organizational directory and personal Microsoft
     accounts".
   - **Redirect URI:** platform **Web**, `<APP_BASE_URL>/connect/onedrive/callback`.
2. **API permissions:** Microsoft Graph, delegated: `Files.ReadWrite`, `User.Read`, `offline_access`. Keep
   `Files.Read` too if it is already there (connections made before writing existed use it). Nothing else,
   and never an `.All` permission: a token that carries more (for example `Files.ReadWrite.All` granted by
   an organization admin) is refused and not stored.
3. **Certificates & secrets:** create a client secret and note when it expires.
4. Set `ONEDRIVE_OAUTH_CLIENT_ID` and `ONEDRIVE_OAUTH_CLIENT_SECRET` and redeploy. A value starting with
   `REPLACE` counts as unset.

OneDrive appears on **Connections → Services** once both are set.

If it doesn't work:

| Symptom | Fix |
| --- | --- |
| OneDrive is listed under **Not on this server** on **Connections → Services** | One of the two variables is missing, empty or still starts with `REPLACE`, or `APP_BASE_URL` is unset. Set them and redeploy |
| Microsoft says the redirect URI doesn't match (`AADSTS50011`) | The app registration's **Web** redirect URI must be exactly `<APP_BASE_URL>/connect/onedrive/callback` |
| Connecting worked for months, then fails for everyone, and connected people lose OneDrive | The client secret from step 3 expired. Create a new one in **Certificates & secrets**, set `ONEDRIVE_OAUTH_CLIENT_SECRET` and redeploy. People may need to connect again |
| "Your organization has to approve Bot RBAC" | See [School and work accounts](#school-and-work-accounts), or try **Connect for reading only** |
| "OneDrive connection expired" | Connecting took too long or finished in another browser. Start again from **Connections → Services** |

### School and work accounts

Many organizations don't let people approve third-party apps themselves. The person then sees "Your
organization has to approve Bot RBAC" and their IT administrator has to grant consent for the organization,
for example with `https://login.microsoftonline.com/<tenant>/adminconsent?client_id=<client id>`. Microsoft
also usually blocks unverified multitenant apps for users of other organizations, so complete **publisher
verification** (Branding & properties, with a Microsoft AI Cloud Partner Program ID) before offering
OneDrive to schools. Personal Microsoft accounts need neither. An organization that lets people approve apps themselves only for
low-risk permissions may allow `Files.Read` but not `Files.ReadWrite`; new connections there then need the
administrator's consent too. Connections already made keep reading.
