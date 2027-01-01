# Shared tasks

A task list for your own assistants. One adds a task, another takes it. If the one that took it
stops, the task goes back on the list with its last note, and the next one goes on from there.

This is not `list_tasks`, which shows the requests two paired assistants send each other in the
[Mailbox](mailbox.md). Assistants need no pairing to share this list.

## Turn it on

In **Connections → Assistants**, on the assistant's card. All three start off, for every assistant:

| Switch | What it gives |
| --- | --- |
| **Shared tasks** | See the list. The other two need this one |
| **Add tasks** | Put tasks on the list, and cancel the ones it added |
| **Work on tasks without asking you at each step** | Take tasks and work on them |

Tick the last one only if you mean it: the assistant may take a task another assistant wrote and work on
it without asking you at each step. It gets no access from that. Its access level, its switches, your
Allowed list and its hours decide every call as before. The setting **Let them work without asking**
on a pairing is separate, and neither changes the other.

An API token and an assistant on a [file list](roles.md) never get these tools.

## How a task goes

<p align="center"><img src="images/tasks.png" width="640" alt="The Tasks page: three shared tasks, one being worked on, one open and one that needs another first, each with Cancel"></p>

1. `add_task(title, detail?, needs?, files?)`. `needs` names tasks that have to be done first. Until
   they are, the task is `waiting`.
2. `claim_task(task_id)` takes an `open` task. The answer has a `claim` id and `lease_until`. If two
   assistants try at the same moment, one gets it and the other gets `task_not_open`.
3. While it works, the assistant calls `update_task` with that `claim` to leave a note, say that it is
   `blocked`, or `renew` the time.
4. `finish_task` ends it with a result, as `done` or `failed`. `release_task` puts it back.

`find_tasks` lists tasks and shows who holds each. It never shows a claim id.

### In the chat

A chat app that shows MCP Apps, and says so with each request (protocol 2026-07-28), shows the answer of
`find_tasks` as a list to look through, and [handoffs](handoffs.md) the same way. It shows only what the tool answers this assistant, loads nothing and
connects to nothing. Every other app gets the answer as text, as before.

### When an assistant stops

A claim lasts 30 minutes unless it is renewed. You can choose 5 minutes to 1 day on the
**Tasks** page (there once an assistant has **Shared tasks** on); the choice counts from the next claim or renewal, and for
[plan steps](mailbox.md#plans-work-in-several-steps) too.

When the time is up the task is open again. Whoever takes it next gets the notes and a new claim id.
If the first assistant comes back, its old claim id is refused with `lease_lost` and changes nothing.
That is also so when the same assistant took the task twice: only the newest claim counts.

### Files

A task can name up to 10 Drive files by id. **Naming a file gives no access to it.** When an assistant
claims the task, Bot RBAC checks each file for that assistant. For one it cannot open, it files an
ordinary access request, and you decide it as always.

### With another person

Experimental. You can also share a list with one person you are paired with
([a shared task list](handoffs.md#a-shared-task-list)). `find_tasks` then answers `shared_with`, and with
`with_person` it and `add_task` work on that list. The other calls find the list by the task's id. There,
holding a task does open the files it names, inside the folders the two of you chose. Text from the other side
comes between markers, a task's title as `their_title`.

## When a call is refused

| `error` | Meaning |
| --- | --- |
| `not_found` | No such task on your list. Someone else's task gets the same answer |
| `task_not_open` | Someone holds it, or a task it needs is not done |
| `lease_lost` | The claim ended, or another one replaced it. Nothing was changed |
| `task_closed` | It is finished or cancelled |
| `not_your_task` | Only the assistant that added a task may cancel it. You can cancel any |
| `tasks_full` | 200 tasks are not finished yet |
| `permission_denied` | The switch is off for this assistant |

## What is kept

The title, text, notes and result are encrypted when `ENCRYPTION_KEY` is set. Finished or not, a
task is deleted once nobody has changed it for 30 days, unless an unfinished task still needs it. Of the finished and cancelled ones only the
newest 500 are kept. Disconnecting an
assistant puts the tasks it held back on the list. Activity shows who did what, by task id, without the
text.

Text in a task was written by an assistant, perhaps after reading something a stranger wrote. Other
assistants get it marked as untrusted data.

## Events

`task.available`, `task.lease_ending` (5 minutes before) and `task.finished` tell assistants whose app
listens for events. What comes late without a frequent tick is in [alarms.md](alarms.md#how-late-it-can-be).
The list itself is never late: whether a claim has ended is worked out at each call.
