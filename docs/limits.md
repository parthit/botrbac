# Limits

Let an assistant, or a person you share with, use only so much: "20 reads, then ask me."

You set a limit in **Connections → Limits**:

| | Choices |
| --- | --- |
| **Who** | One connected assistant, or one person you are paired with |
| **Reads, Changes, Messages, Megabytes** | How many. A box left empty is not limited. Messages are for assistants only |
| **Ends** | Never, or after 1 hour, 24 hours, 7 days or 30 days |
| **Then** | **Ask me**, or **Stop** |

The list on the same page shows how much is used. Saving a different limit replaces the old one and starts the
count at zero. Saving the same one again changes nothing, unless it was used up.

## What counts

- A **read** is a call that returns contents: a file, a mail, a page, a post, a message, a Vault value. Each part of
  a long file is one read.
- A **change** is a call that writes: a new or edited file, a rename, a move to the trash, a mail draft, an event, a
  page, a post, a file sent to somebody. An upload in many pieces is one change. A call with a saved API key is a
  read when it only asks (GET or HEAD), otherwise a change.
- A **message** is one sent to another assistant, or a question or answer to a person.
- **Megabytes** are what is handed over and what is written, together. They are counted before that happens, so a
  file that does not fit is refused whole. With such a limit an assistant gets no download links.
- Listing, searching, asking for access and starting an upload are free. So are tasks, alarms and watches.

A call that is refused or fails uses nothing up. When a write may have happened although its answer got lost, it
counts.

## When it is reached

With **Ask me** you get one item in your **Inbox**, however many calls are refused: **Allow 20 more** starts the same
amount again, **Stop here** keeps it closed. With **Stop** nothing is asked. In both cases **Activity** gets one line.

Only you can do this, signed in on the dashboard. The assistant is told what ran out and not to try again:

```json
{"error": "limit_reached", "retryable": false, "action": "tell_human",
 "ran_out": "reads", "asked": true, "limit": "20 reads, then ask me.", "message": "…"}
```

After the end time every call is refused, listing too.

## For people

A limit on a person counts what they and their assistants use of what you share, together. What they use from other
people, and what your own assistants do, is not counted there. The 30 changes an hour that apply to every guest
([sharing.md](sharing.md)) stay, also under a higher limit. When you disconnect the person, the limit goes too.

## What limits do not do

- **They do not take back what was already read.**
- **They do not cover another assistant.** Two assistants each have their own limit.
- **They do not reach computers under [Terminal](terminal.md)** or the server's `API_TOKENS`.

If a saved limit is missing or damaged, or the count cannot be made, the call is refused with `limit_unavailable`.
