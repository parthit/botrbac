# Handoffs

Give a piece of work to another assistant, yours or another person's, with the files it needs and
nothing else. When the work comes back, or either of you stops it, the files close again.

Handing work to **another person**, **Run freely** and [a task list shared with another person](#a-shared-task-list) are **Experimental**: new, and they may change.

## Start: Google Drive files

1. Turn on **Handoffs** and **Hand work over** for your assistant ([below](#turn-it-on)).
2. Tell it, with your own names:

   ```text
   Hand this to maya@example.com with Bot RBAC: mark what is missing in the launch checklist.
   She may edit "Launch checklist" and read "Meeting notes". Nothing else.
   ```

3. Open it under **Handoffs**, read what will leave, and choose **Send**.
4. Maya picks one of her assistants and accepts.
5. An app that takes [events](events.md) hears of it. For any other, the page has a sentence for Maya to copy
   and send to her assistant, in a new chat:

   ```text
   Work on handoff ho_… in Bot RBAC.
   ```

6. Her assistant works, and she sends you the result.
7. The page names the files that were changed and shows the answer of the [check](#proof). Choose **Accept result** or **Send back**.

Without an assistant, start at **Handoffs → New handoff**.

## Start: unfinished code

Both computers need [Terminal](terminal.md#set-up), `git` and a copy of the same project. Nobody needs Google Drive.

```bash
botrbac handoff create --to maya@example.com --note "sub() is half done"   # you, in the project

botrbac handoff list                                                       # Maya, in her copy
botrbac handoff accept ID                                                  # the same; makes a new folder
botrbac handoff return --changed calc.py --note "Done, tests pass"         # Maya, in the new folder

botrbac handoff apply ID                                                   # you
```

`--changed` names a file Maya says she changed, once for each file. `apply` compares that with what came back. Without it
she is shown the list and asked whether it is right.

`accept ID -- claude` also starts Claude Code in the new folder. That needs its hook
(`botrbac hooks install claude-code --user --allow-unguarded`). A new computer is **Look only**: you can run all of these commands
yourself, but an agent there can only read the work until you give the computer a wider role on **Terminal → Terminals**. With nobody
at the keyboard an agent accepts only sealed work from a computer you [allowed](security-details.md#sealed-handoffs)
(`botrbac handoff keys allow t_…`).

Each one shows everything and asks. `create` and `return` print a link: you press **Send** there, and Maya **Send result**.
`apply` changes your folder only after your yes, and runs your tests only with `--run-tests` and another yes. All of it:
[Handing work over](terminal-reference.md#handing-work-over).

## Sealed or encrypted

You see one of these two lines before you send:

- **Encrypted: our server can open it**. Every handoff of Drive files, and code unless you name a computer.
- **Sealed: only their computer can open it**. Code between two computers that run `botrbac`.

```bash
botrbac handoff keys                                                # Maya: prints her computer's id, t_…
botrbac handoff create --to maya@example.com --to-computer t_…      # you
botrbac handoff keys show t_…                                       # both, with the other's id
```

Compare all twelve words, in person or on a call. If they are the same, each runs `botrbac handoff keys accept t_…`. Until
then you trust our server for the first key. Of a sealed handoff the server still sees who, which computers, when, the size,
the limits, the end, how far it is, the kind of each message, and whether what came back matches, without file names
([how it works](security-details.md#sealed-handoffs)).

## Turn it on

Both switches are on the card of each assistant in **Connections → Assistants**, and start off:

- **Handoffs**: it can work on what it is given, and follow it. Choosing an assistant for a handoff turns
  this on for that assistant, and the page says so beside its name.
- **Hand work over**: it can write handoffs. You can write one yourself on the Handoffs page without it.

An assistant cannot turn on either. If it sends work to one of yours that has Handoffs off, it is told
to ask you.

An API token and an assistant on a [file list](roles.md) never get these tools.

## The Handoffs page

**Handoffs** in the menu lists what waits for you, what is in progress and what is done. Your
Inbox lists what waits as well.

<p align="center"><img src="images/handoff-send.png" width="320" alt="A handoff on a phone before it is sent: who it is for, the two files with Edit and Read, the limits, when it ends, and Send, Change and Delete"></p>

- **New handoff**: who it is for, what to do, which files with Read or Edit, how long, the limits, and up to
  three backups. **Continue** shows everything that will leave. **Send** sends exactly that.
- **While it runs**, its page shows how much of the limits is used, the time left and what the two
  assistants said. The page looks for news every 5 seconds in a free run and every 15 seconds otherwise. **Stop** stays in
  view as you scroll. You can move the end, and add files.
- **When they ask for another file**, choose **Add** or **Deny**. Nothing opens before you add it.
- **When a limit is used up**, choose **Allow 20 more** (or whatever the limit was) or **Stop here**.
- **When the work is back**, the page shows the result and what was checked: **Matches**, **Doesn’t match**
  or **Couldn’t check**.
- **Isolated** is said only of a run that `botrbac` starts in its sandbox. The agent in there cannot reach that person's
  other connections, files, shell or logins. It still reaches its own model's service, and the other side through messages and
  the work it sends back, so what is in the folder can leave those ways. It is that person's computer that says it. We cannot check it.
  `botrbac` says it only after the sandbox reported that all is in place and `botrbac` checked that from outside. It takes it
  back when the run ends, and it runs out after two minutes when that computer is silent. A sandbox image from before this
  cannot report it: build it again ([sandbox-vm.md](sandbox-vm.md)).

**[Run freely](#run-freely)** for all handoffs with one person is on its own page: **Sharing → Pairings → Run freely**. Each of
you turns on your half. There you also choose **Send without asking me**, and one assistant that accepts by
itself, with the most it may take. If that one is a computer with `botrbac`, an agent there starts without you only on sealed
work from a computer you [allowed there](security-details.md#sealed-handoffs).

## Between your own assistants

`create_handoff` with the other assistant's name hands the work over at once. The other one gets a
`handoff.offered` event and reads it with `get_handoff`. It can read and change the
files you named, as far as its own access level goes and never further than the assistant that sent it.

## To another person

1. Your assistant drafts it with `create_handoff`, or you write it on the Handoffs page.
2. You see everything that will leave on one page: the address, the brief, each file with read or
   edit, the limits and the end. Nothing goes before you send it there. If the draft changes while you
   read it, you have to read it again.
3. The other person sees who it is from, the brief and the files' names, picks which of their
   assistants takes it, and accepts or declines.
4. That one assistant can open those files, through the handoff only. They are not added to your
   Allowed list, or to what you share.
5. The result waits for the other person, who sends it to you. You accept it, or send it back once
   with a note.

Someone you are not paired with gets an invite link. It works once, for the address you typed, for up
to 7 days. Before they sign in it only says that someone has a task for them.
They can read the task as soon as they sign in. To take it with an assistant they connect Google Drive
first, and then come back to the task. A computer needs no Google Drive.

You can name up to three backups. If the first person does not accept in the time you set, it goes to
the next. Only one person can hold it.

### What the two assistants can say

A short status goes straight away. Up to five questions can be asked, and each question and each
answer waits for the person whose assistant wrote it. The result does too.

For code, the two sides talk with `botrbac handoff message ID "…"` and `botrbac handoff messages ID`
([Talking while it runs](terminal-reference.md#talking-while-it-runs)). In a sealed handoff the messages are sealed too. Nobody
can look at one before it goes, so they work only between your own computers, or once both of you run freely and the side that writes [runs where its person allowed](#run-freely).

### Run freely

<p align="center"><img src="images/handoff-free-run.png" width="640" alt="A free run: what was used of the limits, the time left, Stop, and what the two assistants said"></p>

If both of you turn on **Run freely**, for one handoff or for your pairing, the assistants can message each
other, return results and send them back without asking. Each of you is left out only while your own side runs
where you allowed it (below). It takes away those taps and nothing
else: another file (what the assistant asked for is on the handoff's page and in your Inbox), more time and a higher limit still need you. At 200 messages, 24 hours (or the end you chose, if that comes first) or when the
two go round in circles, it pauses and asks you. You can both read everything they say, and Stop
ends it for both on the next call.

It never skips your tap for a **new** handoff. Only **Send without asking me** does, a box of its own for that one person, and
then sealed ones go without a tap too. A key or password found on the way still stops it.

A new handoff runs as you set for that person, unless you choose **Ask me** or **Run freely** for it.
The page you approve says which way it will run, how many messages it may take and when it ends. What
was sent as **Ask me** stays that until you change it, whatever the pairing says later. **Ask me again**
on one handoff can only be undone by the person who chose it.

If you let an assistant accept by itself, a later end, more use or another file that goes beyond the
numbers you set waits for you on the handoff's page.

**Where your side runs.** When you turn it on, you choose for your own side:

- **Isolated** (the default): what your assistant writes goes without your OK only while it is a run that `botrbac` started in its
  sandbox and checked. Otherwise its questions, answers and results wait for you. This is looked at on every call. A run that stops
  being isolated has to ask again after two minutes at most. It counts for that one run: another agent on the same computer
  still asks. If one is started outside the sandbox on the same handoff, neither run is isolated any more.
  An isolated agent sends its work back itself, with `botrbac handoff return` in the sandbox. Files that look secret or run by
  themselves stop it, and then you send it, or not.
- **Any assistant**: it goes without your OK wherever it runs. You first tick this: "This assistant may have other
  things connected, like email. Bot RBAC can’t stop it sharing those."

With **Any assistant** on the side that sent it, a coding agent there may send the work back for changes itself, with
`botrbac handoff again ID --note 'TEXT'`, as often as needed. Putting the result in your folder (`apply`) stays yours.

Only the side that does the work can run isolated. So with **Isolated**, the side that sent the handoff is still asked. An
assistant that is connected by signing in, like a chat app, never counts as isolated either, so letting one accept by
itself needs **Any assistant**. No assistant, message or invite can choose this for you. The shared task list does not have
this choice.

Your choice says nothing about the other side: their assistant may have other things connected, and Bot RBAC can’t stop it
sharing what it read.

### A shared task list

<p align="center"><img src="images/shared-list.png" width="640" alt="A shared task list: both halves on, a task that asks for a file with Add and Deny, and the tasks with who did them"></p>

Experimental. You and one other person can let your assistants give each other work without a tap for each piece. Open
**Sharing**, **Shared task list** next to their name. Each of you sets up your own half and turns it on, and
it starts only when both have:

- one folder in your Google Drive, for reading or for editing
- which of your assistants work on it (choosing one turns **Shared tasks** and **Handoffs** on for it)
- limits, an end (7 days unless you choose another), how many tasks may be open (20) and how many may
  be added in a day (50)

> Your assistants decide what to share from this folder. Only put things in it that you’re fine with them
> seeing.

From then on an assistant on either side can add a task with `add_task` and `with_person`, and one of the
chosen assistants on either side claims it. While it holds the task it can open the files the task names,
with `read_handoff_file` and `edit_handoff_file`, and only if they are in one of the two folders at that
moment, or their own person added them for this one task, for reading. When the task is finished, put back or cancelled, or its time runs out, they are closed.

- Only your own side hands over your files. A file in your folder opens for a task when one of your
  assistants named it, in that task or in an earlier one on this list. An id written in a title, note or result
  names nothing.
- A task that names any other file waits: one outside the folders, or one of the other side's that they
  have not named yet. Whoever added it cannot tell which it was, or whether the file exists. The person it is
  asked of decides, and a file they add is for that task only, and for reading.
- Limits count for the whole list, on both sides. The lower one holds, so many small tasks get no further than
  one big one. When something runs out, or the two sides go round in circles, the list pauses until
  the person whose limit it is says to go on.
- What you let go on counts for your side only. If the other person's limit is reached as well, they are asked too.
- Taking a task and putting it back count as messages. A task that was taken five times with no file opened waits
  for the person whose assistant added it.
- A task, note or result that looks like it holds a key or a password waits for the person whose assistant wrote it.
- Both of you see every task, who did it, what it opened and changed, and whether that matches what the
  assistant said.
- What waits for you is on the page and in your Inbox: a file to decide, words held back, a limit that is used up.
  Either of you can press **Stop** or cancel a task there. Assistants on a shared list are never isolated, and the
  page says so next to each.
- **Stop**, unpairing or the end of either half ends all of it on the next call. If the other person
  pressed it, your Inbox says so. A list that starts again starts empty.

## Proof

No AI model decides. For Drive files, the server compares the changes made through the handoff, the files as they are now
and what the agent says it changed. For code, `botrbac handoff apply` does it on your computer.

| Answer | Meaning |
| --- | --- |
| **Matches** | Everything was checked and is as it was said to be |
| **Doesn't match** | Each difference is listed, such as a file that changed and was not mentioned |
| **Couldn't check** | Something could not be read, and it says what |

It says what changed, not whether the work is good.

## What ends it

The files are closed on the very next call after the work was returned, either person pressed Stop, the
end time came, you were unpaired (also when it began with an invite link), either assistant was disconnected, either account was deleted, or
the sender's Google Drive was disconnected. A file that you move out of what you allowed, put in the
trash or take off your list closes at once as well.

These count on the next call or page, also on a server where nothing runs by itself. There, only two things come later: the
notice that something ended, and an offer going to the next backup. They happen when one of you or an assistant looks, or with the
daily clean-up. A backup with an invite link gets it by opening the link.

## How long it is kept

A handoff ends at most 30 days after it was written. All that is kept of it goes 60 days after it was written, the messages with
the next daily clean-up. Code and new files that came with it go as soon as it is over, except code you still have to get. An invite link lasts 7 days. The lines in Activity stay
as long as Activity's others.

Code that you accept on the page can still be put in your folder for 7 days, with
`botrbac handoff apply <id>` on the computer that sent it. After that, or once it is there, the server's copy is gone.

A shared task list goes 30 days after it ended, when a new one starts or when you end the pairing. What each of you chose for it stays until you end the pairing.

## Keys and passwords

Anything written for another person is checked for keys and passwords first. If something looks like
one, it waits for the person whose assistant wrote it, and the other side is not told.

For code from a computer, the page names the file and the line and never the value. To send it anyway,
type the exact name of each file. In a title, a brief or a note there is no way round: take it out.
A sealed handoff is checked only on the computer that sends it.

The page of a sealed handoff cannot show its files, its messages or what a check found: only the two
computers can open them. It shows who wrote and when, and the answer of the check. Nothing can be written
there either: send it back with `botrbac handoff again <id>` on your computer.

## When a call is refused

| `error` | Meaning |
| --- | --- |
| `not_found` | No such handoff for this assistant, or no such file in it. A file next to a handed one gets the same answer as one that does not exist |
| `invalid_state` | It is over, or not at the step this call needs |
| `read_only` | The file was handed over for reading |
| `limit_reached`, `handoff_paused` | It is paused until its person lets it go on |
| `permission_denied` | A person decides this |
| `retry` | It changed at the same moment. Try again |
