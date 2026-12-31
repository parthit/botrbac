# Alarms and watches

Experimental: the tools and their answers may still change.

An alarm tells an assistant that a time has come. A watch tells it that a file changed or that mail
arrived. Turn both on with **Alarms and watches** in **Connections → Assistants**, on the assistant's
card. It starts off. An API token and an assistant on a [file list](roles.md) never get these tools.

Neither gives any access. The event carries the id of the alarm or watch, never the text or the
change. The assistant then does what it may do anyway.

## Alarms

`set_alarm(note, zone, …)` with one of:

| Argument | Rings |
| --- | --- |
| `when="2027-03-05T09:30"` | Once, at that local time, at most two years ahead |
| `every_minutes=60` | Again and again, every 15 minutes at the most often, every 7 days at the least |
| `at="09:30"`, and `days=[0, 4]` | At that local time, every day or on the days named (0 is Monday) |

`zone` is a name such as `Europe/Paris`. `list_alarms` shows the note, the next time and the last one.

**When the clocks change**, an alarm at a time of day keeps to the local time. If that time does not
exist that night, it rings when the clocks jump. If it comes twice, it rings the first time only.

**If a ring is missed**, because nothing looked for a while, the alarm rings once for the newest one,
and `missed` says how many were skipped. Two looks at the same moment ring it once.

Time zone data comes with the server (the `tzdata` package it already uses for [hours](hours.md)), so it
does not depend on what the host has installed.

## Watches

`watch_item(service, item, note?)`:

| `service` | `item` | Event |
| --- | --- | --- |
| `drive`, `onedrive` | A file you allowed, or one in a folder you allowed | `file.changed` |
| `notion` | A page or database you allowed | `file.changed` |
| `gmail` | A label you allowed | `message.arrived` |
| `outlook` | A mail folder you allowed | `message.arrived` |

There is no way to watch a web address.

Every look is made as that assistant, through the service's own check of what you allowed, with the
access level and switches it has at that moment. **Remove the item, the switch or the assistant, and the
watch stops**: `list_watches` then says why, and Activity has a row. Allowing the item again does not
start it again; the assistant sets a new one. Outside the assistant's [hours](hours.md) nothing is
looked at.

Bot RBAC fetches only what shows a change: when a file was last edited, or which message is newest
and when it came. An item is looked at every 5 minutes at the most often. Several changes between two
looks are one event.

## How late it can be

Nothing runs on the server between requests. Something is found to be due when an assistant asks, or
when the server's own tick comes round.

- An assistant that **asks** (its app polls for events, or it calls `list_alarms` or `list_watches`) does not
  depend on the tick. It hears of what is due when it asks.
- An assistant that is **called** (a webhook) depends on the tick. On Vercel the scheduled job runs **once a
  day**, so an alarm, a change or the warning that a task's time is ending can come **up to a day
  late**. A warning 5 minutes ahead is then of no use. For better times, run the tick more often.

A task's lease does not depend on either: it ends on time ([tasks.md](tasks.md)).

## Limits

20 alarms and 20 watches for all your assistants together. At the limit a call is refused with
`too_many_alarms` or `too_many_watches`. An alarm that will not ring again does not count and is deleted
after 7 days. An assistant sees and deletes only its own; for another's it gets `not_found`.
Disconnecting an assistant deletes its alarms and watches.
