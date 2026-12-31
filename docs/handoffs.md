# Handoffs

Give a piece of work to another assistant, yours or another person's, with the files it needs and
nothing else. When the work comes back, or either of you stops it, the files close again.

Handing work to **another person**, and **Run freely**, are **Experimental**: new, and they may change.

## Start: Google Drive files

1. Turn on **Hand work over** for your assistant ([below](#turn-it-on)).
2. Tell it, with your own names:

   ```text
   Hand this to maya@example.com with Bot RBAC: mark what is missing in the launch checklist.
   She may edit "Launch checklist" and read "Meeting notes". Nothing else.
   ```

3. Open it under **Handoffs**, read what will leave, and choose **Send**.
4. Maya picks one of her assistants and accepts. Her assistant works, and she sends you the result.
5. The page shows which files changed. Choose **Accept result** or **Send back**.

Without an assistant, start at **Handoffs → New handoff**.

## Start: unfinished code

Both computers need [Terminal](terminal.md#set-up), `git` and a copy of the same project. Nobody needs Google Drive.

```bash
botrbac handoff create --to maya@example.com --note "sub() is half done"   # you, in the project

botrbac handoff list                                                       # Maya, in her copy
botrbac handoff accept ID                                                  # the same; makes a new folder
botrbac handoff return --note "Done, tests pass"                           # Maya, in the new folder

botrbac handoff apply ID                                                   # you
```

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
the limits, the end, how far it is, and whether what came back matches, without file names
([how it works](security-details.md#sealed-handoffs)).

## Turn it on

An assistant can always follow and work on a handoff that was given to it. To let one of your
assistants write handoffs, turn on **Hand work over** on its card in **Connections → Assistants**. It
starts off. You can write one yourself on the Handoffs page without it.

An API token and an assistant on a [file list](roles.md) never get these tools.

## The Handoffs page

**Handoffs** in the menu lists what waits for you, what is in progress and what is done. Your
Inbox lists what waits as well.

- **New handoff**: who it is for, what to do, which files with Read or Edit, how long, the limits, and up to
  three backups. **Continue** shows everything that will leave. **Send** sends exactly that.
- **While it runs**, its page shows how much of the limits is used, the time left and what the two
  assistants said. The page looks for news every 5 seconds in a free run and every 15 seconds otherwise. **Stop** stays in
  view as you scroll. You can move the end, and add files.
- **When they ask for another file**, choose **Add** or **Deny**. Nothing opens before you add it.
- **When a limit is used up**, choose **Allow 20 more** (or whatever the limit was) or **Stop here**.
- **When the work is back**, the page shows the result and what was checked: **Matches**, **Doesn’t match**
  or **Couldn’t check**.
- **Isolated** is said only of a run that `botrbac` started in its sandbox and checked. It is what the other person's
  computer says about itself. We cannot check it.

**[Run freely](#run-freely)** for all handoffs with one person is on its own page: **Sharing → Pairings → Run freely**. Each of
you turns on your half. There you also choose **Send without asking me**, and one assistant that accepts by
itself, with the most it may take.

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
to 7 days. Before they sign in it only says that someone has a task for them. After that they can read the task at once. They
connect Google Drive before an assistant of theirs can accept. A computer needs no Google Drive.

You can name up to three backups. If the first person does not accept in the time you set, it goes to
the next. Only one person can hold it.

### What the two assistants can say

A short status goes straight away. Up to five questions can be asked, and each question and each
answer waits for the person whose assistant wrote it. The result does too.

### Run freely

If both of you turn on **Run freely**, for one handoff or for your pairing, the assistants message each
other, return results and send them back without either of you. It takes away those taps and nothing
else: another file (what the assistant asked for is on the handoff's page and in your Inbox), more time and a higher limit still need you. At 200 messages, 24 hours or when the
two go round in circles, it pauses and asks you. You can both read everything they say, and Stop
ends it for both on the next call.

It never skips your tap for a **new** handoff. Only **Send without asking me** does, a box of its own for that one person, and
then sealed ones go without a tap too. A key or password found on the way still stops it.

The other person's assistant may have other things connected, like email. Bot RBAC can't stop it
sharing what it read.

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
end time came, you were unpaired, either assistant was disconnected, either account was deleted, or
the sender's Google Drive was disconnected. A file that you move out of what you allowed, put in the
trash or take off your list closes at once as well.

## Keys and passwords

Anything written for another person is checked for keys and passwords first. If something looks like
one, it waits for the person whose assistant wrote it, and the other side is not told.

For code from a computer, the page names the file and the line and never the value. To send it anyway,
type the exact name of each file. In a title, a brief or a note there is no way round: take it out.
A sealed handoff is checked only on the computer that sends it.

## When a call is refused

| `error` | Meaning |
| --- | --- |
| `not_found` | No such handoff for this assistant, or no such file in it. A file next to a handed one gets the same answer as one that does not exist |
| `invalid_state` | It is over, or not at the step this call needs |
| `read_only` | The file was handed over for reading |
| `limit_reached`, `handoff_paused` | It is paused until its person lets it go on |
| `permission_denied` | A person decides this |
| `retry` | It changed at the same moment. Try again |
