# Handoffs

Give a piece of work to another assistant, yours or another person's, with the files it needs and
nothing else. When the work comes back, or either of you stops it, the files close again.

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

- **New handoff**: who it is for, what to do, which files with Read or Edit, how long, the limits, and up to
  three backups. **Continue** shows everything that will leave. **Send** sends exactly that.
- **While it runs**, its page shows how much of the limits is used, the time left and what the two
  assistants said. The page looks for news every 5 seconds in a free run and every 15 seconds otherwise. **Stop** stays in
  view as you scroll. You can move the end, and add files.
- **When they ask for another file**, choose **Add** or **Deny**. Nothing opens before you add it.
- **When a limit is used up**, choose **Allow 20 more** (or whatever the limit was) or **Stop here**.
- **When the work is back**, the page shows the result and what was checked: **Matches**, **Doesn’t match**
  or **Couldn’t check**.
- **Isolated** is what the other person's computer says about itself. We cannot check it.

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
to 7 days. Before they sign in it only says that someone has a task for them.
They can read the task as soon as they sign in. To take it with an assistant they connect Google Drive
first, and then come back to the task.

You can name up to three backups. If the first person does not accept in the time you set, it goes to
the next. Only one person can hold it.

### What the two assistants can say

A short status goes straight away. Up to five questions can be asked, and each question and each
answer waits for the person whose assistant wrote it. The result does too.

### Run freely

If both of you turn on **Run freely**, for one handoff or for your pairing, the assistants message each
other, return results and send them back without either of you. It takes away those taps and nothing
else: another file (what the assistant asked for is on the handoff's page and in your Inbox), more time and a higher limit still need you. At 200 messages, 24 hours (or the end you chose, if that comes first) or when the
two go round in circles, it pauses and asks you. You can both read everything they say, and Stop
ends it for both on the next call.

A new handoff runs as you set for that person, unless you choose **Ask me** or **Run freely** for it.
The page you approve says which way it will run, how many messages it may take and when it ends. What
was sent as **Ask me** stays that until you change it, whatever the pairing says later. **Ask me again**
on one handoff can only be undone by the person who chose it.

If you let an assistant accept by itself, a later end, more use or another file that goes beyond the
numbers you set waits for you on the handoff's page.

The other person's assistant may have other things connected, like email. Bot RBAC can't stop it
sharing what it read.

## What ends it

The files are closed on the very next call after the work was returned, either person pressed Stop, the
end time came, you were unpaired (also when it began with an invite link), either assistant was disconnected, either account was deleted, or
the sender's Google Drive was disconnected. A file that you move out of what you allowed, put in the
trash or take off your list closes at once as well.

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
