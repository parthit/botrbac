# Design: events, tasks, limits and handoffs

The contract every part of this work is built against. Where the code and this page disagree, one of them is
wrong: change both in the same commit. The rules in [security.md](../security.md) apply unchanged.

On this page: [Sources](#sources-and-where-they-differ) · [Rules](#rules-for-every-part) · [Store](#store-keys) ·
[Events](#events) · [Tasks](#tasks-and-leases) · [Clocks and monitors](#clocks-monitors-and-the-tick) · [Limits](#limits) ·
[Secrets](#secrets-check) · [Handoffs](#handoffs) · [Run freely](#run-freely) · [Shared list](#shared-task-list) ·
[Terminal](#handoffs-in-the-terminal) · [Sealed](#sealed-handoffs) · [Proof](#proof) · [Gateway](#events-through-the-gateway) ·
[Who may do what](#who-may-do-what) · [Files](#where-the-code-goes)

## Sources, and where they differ

Read on 2026-12-31: the Events extension (ext-events `537c03d`, stage Beta), `mcp` 2.4.1, Claude Code's MCP page,
Croncierge 0.2.0. ChatGPT's page (`developers.openai.com`) could not be reached from the build machine, so nothing
here claims that ChatGPT works.

| The brief said | The source says | What we do |
| --- | --- | --- |
| Methods: list, poll, subscribe, unsubscribe | There is a fifth, `events/stream` (push). Subscribe and unsubscribe are for webhooks only | The server offers poll and webhook. The gateway also passes on `events/stream` over stdio |
| Subscriptions end when access goes | Polling has no subscription to end | A poll is refused with `Forbidden` (-32024). A webhook gets nothing more, not even an end notice: the brief says to send nothing |
| The server signs webhooks | With a secret the client supplies (`whsec_` and 24 to 64 random bytes) | As the spec says |
| Challenge check | One of four accepted ways | Always the challenge, and the person's approval for a new host |
| Claude Code needs the flag | It also needs 2.1.345 or later, a Pro, Max or Ultra sign-in, an interactive terminal, and a server on 2026-07-28. Stops after 20 answers without the person | Said in the setup guide |
| Events for clients | Spec: protocol 2026-07-28 or later only | The methods answer on both eras: a client that opened with `initialize` gets the same checks. Nothing about it is weaker, and reports say ChatGPT opens that way |

## Rules for every part

1. Access is decided in two places: the role check (`policy.require`) and the allowlist check (`ScopeGuard`). A new
   kind of grant is a new allowlist source for a `ScopeGuard`, never a way around one.
2. A record that is missing, expired, unsigned or cannot be read means no.
3. A record that decides access is signed. Its key prefix goes in `_SIGNED_PREFIXES` and `_NEVER_UNSIGNED_PREFIXES`
   (`store/wrappers.py`): these kinds never existed unsigned.
4. Who a caller is comes from `current_principal`. An argument naming a sender is refused or ignored, never used.
5. Text from another assistant or person is wrapped with `untrusted.wrap` under markers registered for its kind.
6. A change to a stored record is a compare-and-swap in a loop of at most 8, reading again each time. The last
   try refuses with `retry`; it never writes blindly.
7. Only a person can turn on, widen or approve: such functions refuse when `current_assistant` or
   `current_principal` is set, and are reached only by a dashboard form with CSRF.
8. No store or network call on the event loop.
9. Activity rows hold names and ids, never contents. A free-text argument is never in `_AUDITED_ID_ARGS`.
10. New stored kinds are added to `account_erase.py`, `account_data.py`, the privacy page and `tests/store_families.py`.

## Store keys

Below `sdm:`. "Person" keys sit under that person's prefix through `ActorStore`. "Shared" keys belong to two people
and sit beside `bridge:`; code that reads one checks that the caller is a party before anything else.

| Key | Where | Kind | Signed | Encrypted | Lives |
| --- | --- | --- | --- | --- | --- |
| `events:log` | person | list, 1000 kept | no: an event grants nothing | no: ids only | 7 days, checked on read |
| `events:once:<digest>` | person | string | no | | 8 days |
| `events:subs` | person | hash, sub id | yes | secret, sealed for its URL | until `expires` |
| `events:seen` | person | hash, `<grant>\|<event>` | no | | overwritten |
| `events:people` | root | hash of people with a webhook, clock, monitor or lease | no | | while they have one |
| `tasks:index`, `tasks:item:<id>` | person | hash of light rows; string | yes | text | 30 days after the last change |
| `clocks`, `monitors` | person | hash | yes | note | until deleted |
| `limits` | person | hash, `<kind>:<id>` | yes | | with its subject |
| `limits:any` | person | string, a hint for pages only | no | | |
| `limits:n:<digest>` | person | counter | no | | past the limit's end |
| `handoff:rec:<id>` | shared | string | yes | words | 60 days after it was written; it ends 30 days after that moment at the latest |
| `handoff:of:<email>` | shared | list, 200 kept | no: the record says who is a party | | each id with its record |
| `handoff:talk:<id>` | shared | list | rows sealed to their handoff | yes | with the record |
| `handoff:part:<id>:<n>` | shared | string | yes | yes, or sealed by the sender | when it is over. The last result of code that a person accepts on the page: 7 days more, or until the sending computer closes it |
| `handoff:invite:<hash>` | shared | string | yes | | 7 days at most, single use |
| `handoff:list:<link_id>` | shared | string: both sides' set-up | yes | | until its end date |
| `handoff:tasks:<list id>:…` | shared | as `tasks:*` | as `tasks:*` | text | as `tasks:*` |
| `handoff:key:<terminal_id>` | root | string: a computer's public sealing key | yes | | while the terminal is connected |

`incr` gains an amount: `incr(key, ex, by=1)`, on every backend and wrapper. `by` may be negative (a refund). It is
the only change to the store interface.

## Events

Package `botrbac_server/events/`.

**An event** is `{eventId, name, timestamp, data: {type, id, at}}`. Nothing else is ever in `data`: no names, titles, addresses
or text. `id` is what the agent passes to an ordinary tool, which checks access again.

| Event | `id` | Read it with | Goes to |
| --- | --- | --- | --- |
| `access.approved`, `access.denied` | request id | `check_access_request` | the assistant that asked |
| `mail.received` | message id | `get_thread` | the assistant it is addressed to |
| `plan.your_turn`, `plan.finished` | plan id | `get_plan` | the owner of the ready step; both |
| `task.available` | task id | `find_tasks` | every assistant that may claim on that list |
| `task.lease_ending` | task id | `find_tasks` | the holder, 5 minutes before the end |
| `task.finished` | task id | `find_tasks` | the creator |
| `handoff.offered`, `.accepted`, `.message`, `.returned`, `.ended` | handoff id | `get_handoff` | the assistant on the side that must know |
| `clock.due` | clock id | `list_alarms` | the assistant that set it |
| `file.changed`, `message.arrived` | monitor id | `list_watches` | the assistant that set it |

`handoff.message` is for the assistant on the other side: something was said, or its person changed the handoff. A talk makes one event
until that assistant reads the handoff again, so a busy one does not flood the log. A message that is held makes none. The result is
`handoff.returned`.

**One log per person.** `events.emit(email, name, id, to=<grant or "*">, once=<string>)` makes one `log_row` call: it writes the row
unless `once` was seen. `eventId` is a digest of person, name and `once`, so two servers that notice the same thing at the
same moment make one event with one id. `emit` never raises into the caller: a failure is logged, and the thing itself has
already been saved.

**Who gets it.** `may_receive(principal, event)`: the event's reading tool passes `policy.may_call`, the feature behind it is on, and
the row is addressed to this grant or to `*`. Asked by `events/list`, at subscribe, at each poll and at each webhook delivery.
Outside the assistant's hours nothing is delivered and the cursor does not move past what waits.

**Cursor.** Opaque, signed with a purpose key: person, grant, event name, arguments, last `eventId`, when it was made. A cursor that is
not ours, or is another subscription's, is `InvalidParams`. A null cursor means "from now". One older than 7 days, or whose
last event has left the log, gives `truncated: true` and a fresh cursor.

**Cost.** An empty poll reads `events:log` once. `clock.due`, `file.changed`, `message.arrived`, `task.*` and `plan.your_turn` first read one hash to see what
is due. At most one write in two minutes, to note who is listening (`events:seen`; the time is in the cursor).

**`nextPollMs`.** 30 000. 3 000 while the log's head has a request this assistant filed in the last 15 minutes that is still
undecided (`request_filed` leaves a row that is never delivered), 5 000 for 2 minutes after any event.

**Webhooks.** `events/subscribe` needs a connected app (not an API token). In order: arguments, permission, URL (`https`, port 443, no
credentials, query or fragment, no IP literal), every address public, host rule, challenge, save.

- Host rule. A host on `WEBHOOK_HOST_ALLOWLIST` follows today's wake-up rule: the first is used at once and the Inbox names it, a change to
  another waits for the person. A host that is not on that list always waits for the person, the first one too. While it waits the answer
  is `Forbidden` saying where to approve.
- Subscription id: digest of (person, grant, url, name, canonical arguments). Subscribing again replaces the secret, URL checks and expiry.
  24 hours is granted at most; `refreshBefore` is never null.
- A subscription has its own cursor. Delivering is: read the log from there, post, move the cursor with a compare-and-swap. A crash repeats
  a delivery, never loses one.
- First try inside the request that caused the event, 4 seconds, one try. Then at each tick or later event: after 1, 5, 15 and 60 minutes. After 5
  failures it is suspended until refreshed. `410` and `413` are not tried again.
- A host is looked up only once the person allows it: a lookup already tells something. After a no, the same assistant cannot ask for that host again for 24 hours.
- When the access is gone nothing is sent, not even an end notice, and the subscription ends.
- The address is resolved and checked for each delivery and the connection goes to that address (`wake.py`: the pinned connection is
  shared, not copied). No redirect is followed. A response body is read to 512 bytes and never stored or shown.

**Once, not twice.** An existing wake-up is skipped for a message when that assistant has a live webhook subscription to `mail.received`, or
polled for it in the last 3 minutes. If the delivery then fails, or the poller has not come back 3 minutes later, the
wake-up is sent (at the next tick or event). One mark per message (`bridge:woke:<msg_id>`) covers both.

A plan step handed over is one happening too: an assistant that listens for `plan.your_turn` gets that and no `mail.received`. Low-priority mail makes no event.

**Capability.** `{"listChanged": false}`. Off with `EVENTS_ENABLED=0`. Push is never listed by the server.

## Tasks and leases

`botrbac_server/leases.py` holds what plans and tasks share, moved out of `bridge/plans.py`: dependency states, "what became ready", the lease and
the compare-and-swap loop. `botrbac_server/tasks.py` holds `TaskList(space)`. A **space** says where records live and who may do what: a
person's own list, or a shared list between two people. There is one implementation.

```
waiting --(needs done)--> open --claim--> working <--> blocked
open, working, blocked --finish--> done | failed         (working and blocked: the holder only)
working, blocked --release, or the lease ends--> open
any unfinished --cancel--> cancelled                     (the creator, or the person)
```

`done`, `failed` and `cancelled` are final. A task whose need failed or was cancelled stays `waiting` and says why; a new one may not need such a task.

**Record:** `{id, title, detail, needs[], files[], state, by, holder, claim, lease_until, notes[≤20], result, outcome, created_at, updated_at}`.
`files` holds Drive ids. Title 120 characters, detail and result 2 000 each, a note 500, 200 open tasks a person.

**Lease.** 30 minutes, 5 to 1440 by the person's choice. `claim` is a random id, new at each claim, returned to the holder. Renew, update,
block, release and finish need the caller to be the holder **and** to send the current `claim`; otherwise `lease_lost`, and nothing
is written. An ended lease is worked out when the record is read, so it needs no worker, and is `lease_lost` even when nobody has claimed the task since. Whoever claims next gets the last note.

**Files.** Naming a file gives nothing. `claim_task` checks each named file against the caller's own reach and files one ordinary access
request for each it lacks (the existing 24-hour rule for refused ones holds).

**Per assistant** (switches on its card, all off until ticked): `tasks` (look), `tasks_create`, `tasks_claim`. The page says that ticking the
last lets it work on tasks without asking at each step. This does not touch **Let them work without asking**.

**Tools:** `find_tasks(task_id?, state?, with_person?)`, `add_task(title, detail?, needs?, files?, with_person?)`, `claim_task(task_id)`,
`update_task(task_id, claim, note?, blocked?, renew?)`, `finish_task(task_id, claim, result, outcome?)`, `release_task(task_id, claim, note?)`,
`cancel_task(task_id)`. The existing `list_tasks` (requests between two assistants) is unchanged. `with_person` names a shared list.

**Plan steps** get `lease_until` when set `working`. `update_step` by its owner renews it. A step whose lease ends is `ready` again and `plan.your_turn` fires
again. The owner of a step does not change, so no `claim` is needed; an update from a step that was set `ready`, taken up and
finished since is refused as today. A plan stored before this has no lease and never times out.

## Clocks, monitors and the tick

**Clock:** `{id, grant, note, zone, when | repeat, next, paused, last}`. `repeat` is `{every_minutes ≥ 15}` or `{at: "HH:MM", days: [0-6]}`. `zone` is an IANA name.
A local time that does not exist (spring) runs at the first moment after the gap. One that comes twice (autumn) runs the first
time only. Late by more than one round, it fires once for the newest round and counts the missed ones. 20 a person.
Tools: `set_alarm`, `list_alarms`, `delete_alarm`.

**Monitor:** `{id, grant, service, item, seen, next_check, paused}`. `service` is `drive`, `onedrive`, `notion` (`file.changed`), `gmail` or `outlook` (`message.arrived`).
Every check asks that service's own allowlist check first, as that assistant (its level, switches and file list). Not allowed any more: the
monitor is stopped and says so. Nothing is fetched but a revision marker or the newest message id. Checked at most every 5 minutes.
20 a person. A stopped watch does not start again; the assistant sets a new one. Tools: `watch_item`, `list_watches`, `stop_watch`.

Alarms and watches need the switch `alarms`, off for every assistant until ticked. Tasks and alarms are each a part for Hours.

**The tick.** `events.due` holds the parts that can have something due (`Due` in `events/__init__.py`) and finds what is due for one person: clocks, monitors, ending leases, handoff ends and backups, webhook retries,
late wake-ups. Each thing it does is claimed first (`events:once`, or a compare-and-swap on `next`), so running twice does it once.

- A poll runs the part its event needs, for its own person.
- `GET /internal/tick` with `CRON_SECRET` goes through `events:people` until 50 seconds are used, and starts the next run where it stopped.
- `botrbac serve` calls it every 60 seconds by itself. `/internal/sweep` (daily on Vercel) also runs it.

Without a frequent tick, a **webhook** client gets clocks, monitors, lease warnings and retries up to a day late. Polling clients do not
depend on it. Access, mail, plan and handoff events are sent when they happen. The page and docs say this.

**Hours** hold as for any event: due inside closed hours, delivered when they open.

## Limits

`botrbac_server/limits.py`. A subject is an assistant (`app:<grant>`), a person paired with (`peer:<email>`), a handoff (`handoff:<id>`) or a shared list (`list:<id>`). A
record: `{reads, changes, messages, bytes, lasts, ends_at, at_limit: "ask" | "stop", period, started_at, out, out_at, waiting, stopped}`; an absent number is no limit.

- `charge(subjects, kind, by)` runs after the role and hours checks and before the tool, which checks the item: a refusal there gives it back. `n = incr(by)`; allowed only when `n` is within the limit. If not, or if
  the action then fails, the same amount is given back. The number of allowed calls can never pass the limit, at any concurrency.
- Bytes are charged once known and before they are handed over or written.
- A counter or record that cannot be read refuses (`limit_unavailable`). The signed grant, pairing, handoff or list says that a limit was
  set (`Subject.marked`), so a record that has gone missing refuses. Removing a limit keeps an empty record.
- Saving the same limit again changes nothing unless it was used up.
- Several subjects can apply to one call. Each must allow it.
- `ask`: the first refusal sets `waiting` with a compare-and-swap, which makes exactly one Inbox item. **Allow 20 more** starts a new `period`: the
  counter's key holds the period, so it starts at zero with the same allowance. **Stop here** keeps refusing.
- The refusal is `limit_reached` with what ran out and that the person was asked. It never invites a loop.
- `GUEST_WRITES_PER_HOUR` (30) still applies to every write into another person's file, above any limit.
- Text: "20 reads, then ask me." Never tokens: we cannot see them.

What counts: a **read** is a call that returns contents; a **change** is a call in `changes_something` that writes to a service. Listing and searching
are free. Both sets are named in `policy.py`, and a test fails for a tool in neither.

## Secrets check

`botrbac_cli/secretfiles.py` (the server may import the CLI package, never the reverse): `SECRET_GLOBS`, `NOT_SECRETS`, `RUNS_LATER_GLOBS` (moved from `sandbox/fsrules.py`,
which imports them), `secret_file(path)`, and `find_secrets(text, name) -> [Finding(file, line, kind)]`.

A `Finding` never holds the value. Kinds: private key blocks, known token shapes (AWS, GitHub, Google, Slack, Stripe, OpenAI, Anthropic, npm, PyPI, JWT, our own), and a
long random string beside a word such as `secret`, `token` or `password`. Added and context lines of a diff both count. Each pattern runs in linear time.

- Terminal: a match stops the send and names file and line. `--allow-secret <exact path>` lifts it for that file.
- Server: every brief, message, task, note and result between two people. On a match the item is **held** for its own person. The other side sees nothing.
  All that crosses is looked at, ids and file names too, after invisible characters were taken out, in `talk.secrets_in`. What waits is shown whole to its person.
- `changed` (of `return_handoff` and `finish_task`) takes only ids of the files that were handed over. Anything else is refused and not repeated.
- A name that the other side chose (an assistant's) is shown in quotes, after the address of whose it is.

## Handoffs

Package `botrbac_server/handoffs/`.

**Record:** `{id, v, from: {email, grant?, terminal?}, to: {email?, grant?, terminal?}, backups[], link_id?, title, brief, items: [{id, name, mime, may: "read" | "edit", basis, sent}], limits, ends_at,
accept_by, mode: "ask" | "free", free: {from, to}, kind: "files" | "code", sealed, state, turn, questions, result, ledger[], proof, where, history[]}`.

`kind: "files"` hands over Drive files. `kind: "code"` carries a bundle from a computer. Drive files only, never folders, 20 at most.

```
draft      -> offered (the sender approves)             | cancelled
offered    -> accepted | declined | expired | cancelled | offered (next backup)
accepted   -> working (first use)                       | cancelled | expired
working    -> returned                                  | cancelled | expired
returned   -> closed (accepted) | working (sent back)   | cancelled | expired
declined, expired, cancelled, closed: final
```

Every other move is `invalid_state`. A table in code (`MOVES`) lists each with who may make it, and a test tries the full product. `paused` is a flag on `accepted` and `working`: nothing
but reading the status works while it is set.

Sent back once in **ask** mode, any number of times in **free** mode within the message limit.

**The grant** is the record. There is no second copy to forget to delete. `HandoffGuard` is a `ScopeGuard` whose allowlist is, on each call, the items of one handoff, and only when all of
this holds: the signature, the state (`accepted` or `working`), not paused, before `ends_at`, the caller is the receiving person **and** the chosen grant, the pairing named by `link_id` is still active, both
accounts exist and the sender's connection still works. Then Drive is asked as the sender, as for shared files.

- `basis: "allowed"`: the item was on the sender's Allowed list when sent. It must still be. `basis: "picked"`: the person chose it on the dashboard
  though their assistants cannot open it. Kept out, trashed or gone ends either.
- The level is the lowest of the item's `may`, the receiving assistant's level and, when an assistant drafted it, that assistant's level and reach.
- A refusal for a file next to a handed one, and for one that does not exist, is the same `not_found`.
- Disconnecting the sending or the receiving assistant ends it. So does deleting either account.

**Between your own assistants** `create_handoff` offers it and the receiver accepts by opening it (`get_handoff`). No tap: both act for you, and the receiver's reach is capped as above.

**To another person** `create_handoff` leaves a `draft`. Only the person approves, on one page that lists every file with read or edit, limits, end, address, backups and the kind of protection.
What was approved is what is sent: the form carries a digest of the draft, and a draft that changed meanwhile must be read again. The receiving person picks one of their assistants and accepts or
denies on the dashboard. A tool cannot accept on a person's behalf.

**Invite link.** `/handoff/i/<token>`: 256 random bits, stored as a hash. Before sign-in the page says that someone has a task for you, and nothing else; the answer is the same for a used, expired or made-up token. After
sign-in the address must be the one typed, else the same page. Use is `getdel`, so once. It makes no pairing and shows nothing else of the sender's. On a server limited to certain addresses
(`ALLOWED_EMAILS`) an address outside it cannot sign in, and the sender is told before sending.

**Ask me mode.** Status lines, up to 5 questions, and the result. A question waits for the asker's person, then for the other's person, who writes or approves the answer. The result waits for the receiving person to send it.

**Backups.** Up to 3, in order, approved together. `accept_by` moves the offer on: `turn` goes up by one in the same compare-and-swap that changes `to`. An accept names the turn it was shown, so the first person
accepting late is refused. Only the person whose turn it is sees anything.

**Tools:** `create_handoff`, `list_handoffs`, `get_handoff`, `read_handoff_file(id, file_id)`, `edit_handoff_file(id, file_id, content)`, `message_handoff(id, kind, text, turn: for again, whose result it is)`, `return_handoff(id, summary, changed[], tests?)`. In the two file tools `id`
is a handoff or a claimed task of a shared list. Feature `handoffs`, off until the person turns it on or chooses that assistant for a handoff or a shared list; listed once the person has one.

Result files use the held files people already send each other (`drops.py`), with the handoff in place of the pairing check.

## Run freely

**Each side's `where`.** Whoever turns it on (for the pairing, in a draft, while accepting, or on one handoff) also says where
their own side runs: `isolated` (the default, also when a form or an older record leaves it out) or `any`, which needs a tick beside
the warning each time it is saved. With `isolated`, that side's approvals are lifted only while its holder is a run that `botrbac`
started and checked; otherwise it is Ask me for that side and says "Waits for you: it does not run isolated." Decided on every call.
A report of `isolated: true` counts for 120 seconds, and only while the handoff is accepted or working; the computer repeats it every
30 seconds, and a repeat that changes nothing writes no Activity row. Only the receiving computer reports, so the sending side is
lifted only with `any`. Accept by itself with an assistant that is not a computer needs `any`. No tool, message, terminal request or
invite sets it. In `view`, `mode` is what holds for the viewer's side now, and `free` is `{you, them, on, where, note, warning}`.

A switch each side sets on the dashboard, for a pairing (in the signed link record, as `ask` is) or for one handoff. Each side's choice is a random id, new each time. The mode is on only while both ids are there, and a
handoff notes both when it starts: turning it off and on does not bring an old run back.

- On: `message_handoff` goes to the other agent at once and wakes it. Results return without a tap. Returned work can be sent back again.
- Never lifted: the items, their level, limits, end time, secrets check, signing, Activity, proof. Asking for another file makes an access request for the **sender**, and it waits.
- `messages` limit 200 and `ends_at` 24 hours unless changed. At either it pauses and asks both people.
- Loop check, on digests of folded text: the same message three times in the last ten, or 30 messages with no file opened, changed or returned. It pauses.
- **Stop**, by either person, is `cancelled`. Every call reads the record first, so the next one is refused on both sides.
- **Accept by itself** (per pairing, per side): one named assistant, with the most reads, changes, hours and open handoffs. An offer above any of them waits for the person. A chosen assistant that was disconnected turns it off.

**Where it runs.** `where` is `isolated` only when the receiver's computer reported, in a request signed with its own key, that `botrbac` started the agent in the sandbox and its checks passed: no other MCP server, no home folder, no shell outside, only the
model's own host on the network. Everything else, and anything missing, is `not isolated`. It is the receiver's computer that says so, and the sender's page words it that way.

## Shared task list

One per pairing: `handoff:list:<link_id>` = `{id, sides: {a, b}, stopped}`. A side is `{on: <random id>, folder, may, grants[], limits, ends_at, warned}`, set by its person on the dashboard. It works while both sides are on, neither has ended, and the
pairing is active. Its tasks are `TaskList` in a shared space; its limits are the subject `list:<id>`, also `tasks_open` (20) and `tasks_a_day` (50).

- A file of a side's folder opens through a task only if an assistant of **that** side named it, in this task or in an earlier one of this same list id. The set of named files is `handoff:tasks:<id>:named` (signed, hashed ids, 2000 at most, gone with the list).
  It is checked when a task is added and on every open. An id in a title, detail, note, result or `needs` names nothing.
- A task that names any other file (outside the folders, the other side's and not yet named by them, or made up) is `held`, with one answer for all of these. A file the adder's person has is asked of that person, every other one of the other person, there or not. Google Drive is not asked about the other side's unnamed file.
  Yes adds the file to that task only, for reading, and names nothing.
- The grant: `HandoffGuard` with the files the claimed task names, for the holder, while the lease runs. On each call the file must also be under the folder now, by the ordinary walk up from the file. Folder listings and search are not offered.
- Conversation, loop check, pause, Stop, ledger and proof are Run freely's own code, with the list as the subject.
- Stop, unpairing, or either side turning off ends the list id. A new start has a new id, so no old claim or task comes back.
- Every step counts as a message and for the loop check: add, claim, note, finish, release. After 5 claims with no file opened the task is `held` for the person whose side added it (`settle`). A release or a lapsed claim that brought nothing (no file opened, no note) sends no `task.available`.
- Going on after a pause counts for that person's side only: each has their own cap of tasks a day, and the loop check starts again only when both said so.
- An edit happens only where the folder's side chose edit.

## Handoffs in the terminal

`botrbac_cli/handoffs/` and `/api/terminal/handoffs/*`. Each request is a POST signed by the computer's key (`identity.py`), which these routes require.

- `create --to <address | assistant | computer> [--note] [--file] [--test] [--until] [--read-only] [--allow-secret PATH] [--include-prompts]`: shows the base commit, every file and the size, then asks. Without a terminal to ask at, it needs `--yes`.
- The brief is built without a model: branch, base, changed files with counts, the last test command and exit code if known, the note.
- `accept <id>`: a new worktree on a new branch beside the repository (agents may not write in botrbac's own folder), at the base commit (which must be in this clone), then the patch. The agent runs under a role that is the lower of this computer's role and the handoff's.
- `return`, `apply`: see [Proof](#proof). `apply` shows the diff, then asks, then applies after a check. The index is left alone. It never runs anything.
- The way back is a patch on top of what was **sent** (base, patch and untracked files together: `tree`), since the sender's folder still holds the half-finished work. A folder that is not
  exactly that any more is said to have changed since, and nothing is applied.
- Also `list`, `show`, `stop`, `keys`.

**Bundle:** `{v, base, tree, over, patch, untracked: [{path, mode, sha256, content}], brief, tests, claimed, notes, may, salt}`, 5 MB at most, in pieces. Before use on either side every path is refused if it is absolute, has `..`, a NUL or a Windows alias, passes through a symlink, is a symlink or a submodule, is under `.git`,
or matches `RUNS_LATER_GLOBS` or `SECRET_GLOBS`, unless that exact file was allowed on this computer. git runs with hooks, filters, external diff and system config off.

**Out of tokens.** Where an agent documents a hook for its usage limit, the hook offers the command. It sends by itself only where the person turned that on for that one receiver.

## Sealed handoffs

`botrbac_cli/handoffs/seal.py`, between two computers. Each makes an X25519 key at login, beside its signing key, and never sends the private half. The public half is registered in a signed request.

- Seal: X25519 with a one-time key, HKDF-SHA256, AES-256-GCM, as `sealing.py`. Signed by the sender's Ed25519 key. Associated data: version, handoff id, sender and receiver address, both computers' ids and keys, `turn`, direction, sequence number.
- **Words to compare:** twelve words (120 bits) from both computers' addresses, ids, sealing keys and signing keys, the same on both screens. A server
  in the middle can try keys on both sides until the words agree, so N bits give only N/2: six words would take 2^30 tries, twelve take 2^60, each
  slowed by scrypt. The first key is remembered as not compared, and the CLI says so. Another key for a known computer, or a second computer of a
  known person, stops sending and opening until `botrbac handoff keys accept`. An agent's hook refuses that command.
- Boxes of one handoff, turn and direction are numbered from 1 and opened in order, once each.
- A new computer has a new key and new words. Removing a computer deletes its key and ends its open handoffs.
- The server sees: who, both computers, when, size, state, limits, end time. Not the title, brief, paths, messages, patch, results or test output. For a sealed handoff the title field is empty and the page says **Sealed handoff**.
- Labels, exactly: **Sealed: only their computer can open it** and **Encrypted: our server can open it**. One function decides (`protection(record)`), from the record's `sealed` flag, which is part of what is signed.
- Drive files, backups by invite link and hosted assistants are never sealed.

## Proof

No model decides. `matches`, `differs` with each difference, or `unknown` with the reason. Anything skipped makes it at best `unknown`.

**Files** (`handoffs/proof.py`): at send, each file's id, revision and checksum. At accept, compare: another revision means the sender or someone else changed it since, and it is said. Each edit through the grant goes into `ledger` with the revision it made. At return: claimed
against the ledger; the ledger's last revision against the file now. A revision that is not in the ledger is **changed by someone else**, a case of its own. A file the agent could not have reached is never blamed on it.

**Code** (`botrbac_cli/handoffs/verify.py`): base commit there; patch hash as sent; files in the patch against files claimed; files outside what was handed over; `git apply --check`; the test command, only if the person agrees, in the sandbox when it is set up.

A ledger row is written before the edit with an empty revision and filled in after; `before` holds the revision it
replaced. A test command that was not run again, or a claim that was not made, is a skipped check.

## Events through the gateway

- Pattern `event/<server>/<name>`, wildcards as for tools. The Look only role holds none and gets none: `*/read*` and the like never match an id that starts `event/`. `*` (No limits) matches all. Not listed: hidden, refused, logged, with the "To allow it" link.
- Names: `<server>__<event>`. The gateway serves `events/list`, `events/poll` and `events/stream` over stdio on 2026-07-28 and asks each upstream in the era it speaks.
- The role is read again for each event. When it no longer allows the event: dropped, and a stream gets `terminated`. Other changes to a role do not end a stream.
- Cursors are tied to server, event and arguments. A new login makes old ones invalid.
- `--role` and subagent narrowing apply through `Enforcer`, as for tools.
- `botrbac listen [--server] [--event] [--arguments] [--agent]` prints one JSON line an event.
- **Sender names.** `sender_fields` in a server's entry names tool arguments and event arguments to overwrite with this agent's name and computer; `botrbac servers add --template croncierge` sets `from`, `agent` and `unread_by`. `all: true` is refused where a sender field applies. Without a computer name from the website, a call that needs a sender is refused.
- Role templates: *Croncierge worker* (read, claim, update, finish, its own events) and *Croncierge viewer* (read tools only).

## Between the handoff parts

What the handoff builders hold each other to. A change here goes through the lead.

**Sending from a terminal.** A person at a keyboard and an agent running a command look the same to the CLI, so a terminal never counts as the person's
approval towards someone else. `create` to **another person** leaves a `draft` and prints the link to approve it; the page shows what the server can see
(files and size, or for a sealed one the size, the receiving computer and a check code that the CLI printed too). It goes at once only where that person turned on **Send
without asking** for this receiver, on the dashboard, and the secrets check is clean. `create` to an own assistant or computer goes at once.
`accept` of another person's handoff asks at the keyboard and is refused by the hook when an agent runs it, except under **accept by itself**.
`apply`, `--allow-secret`, `--include-prompts` and `--yes` for another person's patch are refused by the hook too.

**Routes** under `/api/terminal/handoffs/`, each a signed POST with a JSON object, answering JSON or `{"error": code, "message"}`:

| Route | Takes | Answers |
| --- | --- | --- |
| `create` | `to` (address, assistant id or terminal id), `title`, `brief`, `kind: "code"`, `sealed`, `to_terminal?`, `parts`, `size`, `files: [{path, change}]`, `base`, `patch_sha256`, `limits?`, `ends_at?`, `check` | `id, turn, state, approve_url?` |
| `part` | `id, turn, direction, seq, data` (512 KB of text at most), `upload?` | `ok`. `upload` is a random name (32 hex characters) for one try to send a result back. The first piece of another try, from the same computer and before that turn has a result, takes the place of all pieces of the one before; what still comes of a replaced one is refused |
| `get_part` | `id, turn, direction, seq` | `data` |
| `list` | | `handoffs: [view], auto: {to, name} \| null` |
| `show` | `id` | `view` |
| `accept` | `id, turn` | `view` |
| `decline`, `stop` | `id` | `view` |
| `message` | `id, kind, text` (or a sealed box) | `view` |
| `messages` | `id, after` | `messages, state` |
| `return` | `id, turn, parts, size, summary, claimed: [path], tests?, patch_sha256, upload?` (the same name as its pieces) | `view` |
| `again` | `id, note` (sent back; raises `turn` by one) | `view` |
| `close` | `id, proof` | `view` |
| `where` | `id, isolated, checks: {name: bool}` | `view` |
| `keys` (exists), `key` (exists) | | |

For a sealed handoff `title`, `brief`, `files`, `base`, `summary`, `claimed`, `tests` and `patch_sha256` are refused if sent: they are inside the boxes. `create` with `sealed` needs `to_terminal`.

- `from` and `to` in a view also carry `terminal` (a computer's id or null), and `keys` answers for the two computers of one handoff.
- `part.data` is a piece of at most 360 KB of the bundle's ASCII JSON, or one sealed box of such a piece. `size` is the sum of the lengths: 5 MB of bundle, so about 7 MB sealed.
- `get_part` with direction `out` works for the chosen receiver already while `offered`, so that everything is checked before accepting. The approval page says that they can read it before they accept.
- `auto` is the one receiver the person set **send by itself when an agent runs out of tokens** for. Missing means never.
- A `code` view has `auto_accepted`: whether **accept by itself** took it. That alone is never enough on a computer: an agent's `accept` with nobody there needs a sealed handoff from a computer whose words were compared and that a person allowed here with `botrbac handoff keys allow`.

**Order and rules the parts agreed on while building:**

- `create` comes first and leaves a `draft`, empty when sealed. From then on `keys` answers the two computers of that handoff. Then come the parts. With the last one in, it goes out if it may; that answer carries `state`, and `approve_url` when it waits. A draft whose parts are not all in cannot be approved and goes after an hour.
- `to_terminal` has to be a computer of the person in `to`, paired with the sender. Everything else gets one and the same refusal.
- Only **Send without asking** for that receiver skips the tap for a new handoff, sealed or not. **Run freely** never does: a new file needs a tap. The page says that a sealed one was checked for secrets only on the sending computer.
- `return` and `again` towards another person wait on the dashboard unless the handoff runs freely. The answer is the view and `approve_url`.
- The server reads and compares unsealed bundles itself. A secret found in a file is let through only by its exact name, typed by the person: `approve(email, id, digest, allow_files=[...])`. One found in the title, the brief or a note has no way through.
- `return` comes after its parts, and `parts` and `size` are checked then. `claimed` missing means the agent did not say; `[]` means it said nothing changed.
- `ends_at` is in seconds since 1970. An unknown id and somebody else's are the same 404.
- Neither `create` nor `return` runs the tests a side names. `apply` does, only after the person said yes.
- `apply` also takes a folder where other files were committed since; a file of the patch that changed there is a conflict.

**View:** the record as one side may see it: `id, state, turn, mode, kind, protection, title, brief, from {name, email}, to {name, email}, yours: "sent" | "received", items, limits_text, used_text, ends_at, accept_by, where, result?, proof?, parts, size, paused?, history`.
Other parties' text is wrapped for tools, plain (and escaped by the template) for pages, plain for the CLI, which prints it with control characters removed.

**Service** (`handoffs/service.py`, class `Handoffs`), for the pages; each refuses when an assistant is calling: `drafts/list_for(email)`, `view(email, id)`, `preview(email, id) -> (view, digest)`,
`approve(email, id, digest)`, `new_draft(email, form)`, `accept(email, id, turn, grant, where)`, `decline(email, id)`, `stop(email, id)`, `close(email, id)`, `send_back(email, id, note)`, `answer(email, id, question_id, text)`,
`release_result(email, id)`, `set_free(email, id, on)`, `allow_more`, `extend`, `add_items`, `talk(email, id)`. `handoffs/free.py`: `pairing(email, link_id)`, `set_pairing(email, link_id, on, accept_with, limits, send_without_asking)`. `handoffs/shared.py`:
`setup(email, link_id)`, `save_side(email, link_id, ...)`, `stop(email, link_id)`. `handoffs/records.py` holds the record, `MOVES` and `protection(record)`.

**Proof** is pure: `proof.at_accept(sent, now) -> Report`, `proof.at_return(sent, ledger, claimed, now) -> Report`, where `now` maps a file id to `{revision, checksum} | None` or a reason it could not be read. `Report` is `{answer: "matches" | "differs" | "unknown", differences: [{kind, item, said, found}], skipped: [reason]}`.
The CLI's `verify.check(bundle_sent, bundle_back, claimed, repo, run_tests) -> Report` gives the same shape, so one template and one text renderer show both.

## Who may do what

| | Assistant | Its person | Other person's assistant | Other person |
| --- | --- | --- | --- | --- |
| Subscribe, poll | its own events | sees and ends any | no | no |
| Approve a webhook host | no | yes | no | no |
| Set lease length, task switches, limits | no | yes | no | for their own side |
| Draft a handoff to a person | yes | yes | no | no |
| Send it, add backups, raise a limit, add a file, extend | no | the sender, on the dashboard | no | no |
| Accept, choose the assistant | no (accept-by-itself: the server, by a person's rule) | no | no | yes |
| Open or edit a handed file | no | no | the chosen one only | no |
| Turn on Run freely or a shared list | no | their half | no | their half |
| Stop | no | yes | no | yes |
| Apply a patch | no | yes, at the terminal | no | no |

## Where the code goes

| Part | New files | Shared files it needs changed (by the lead) |
| --- | --- | --- |
| Events | `events/{__init__,log,extension,webhooks,due}.py`, `tests/test_events*.py` | `server.py`, `config.py`, `ops.py`, `serve.py`, `access.py`, `bridge/mail.py`, `bridge/webhooks.py`, `wake.py` |
| Tasks and time | `leases.py`, `tasks.py`, `clocks.py`, `monitors.py`, `tools/tasks.py`, `tools/time.py` | `policy.py`, `tool_listing.py`, `bridge/plans.py` |
| Limits | `limits.py` | `store/*`, `policy.py`, `external.py`, `service.py` |
| Gateway | `botrbac_cli/events.py`, `botrbac_cli/listen.py` | `gateway.py`, `patterns.py`, `terminal/roles.py`, `main.py` |
| Crypto and secrets | `botrbac_cli/secretfiles.py`, `botrbac_cli/handoffs/{seal,words}.py` | `sandbox/fsrules.py`, `identity.py`, `terminal/device.py` |
| Handoff server | `handoffs/{records,service,guard,talk,free,shared}.py`, `tools/handoffs.py`, `terminal/handoffs.py` | `server.py`, `policy.py`, `drops.py` |
| Handoff CLI | `botrbac_cli/handoffs/{bundle,paths,worktree,commands,brief}.py` | `main.py`, `hooks.py` |
| Proof | `handoffs/proof.py`, `botrbac_cli/handoffs/verify.py` | |
| Interface | `pages/{handoffs,tasks}.py`, templates, `apps.py` | `dashboard.py`, `inbox.py`, `ui.js`, `app.css` |

Pages carry no stage tags (`tests/test_repo_guards.py`), so **Experimental** is said in the README, the guides and the site, not on the dashboard.

## Settled while testing

- Where it runs: `isolated` is said only after the sandbox signalled that everything is in place and `botrbac` checked it from outside. It is repeated every 30 seconds, holds 120 seconds from the last report, and is taken back when the run ends.
- After a person accepts a returned result on the website, its pieces stay 7 days for `apply`, and are deleted once it is applied.
- The claim comes from `--changed`, or from a person's yes to the list they were shown. An agent has to name the files.
- Proof: a ledger row is written before the edit with an empty revision and filled in after; `before` holds the revision it replaced. A test command that was not run again, or a claim that was not made, is a skipped check. A rename needs both paths claimed. A protected path counts as outside unless it was allowed. The server cannot tell the sender's own edit in Drive from someone else's, so it says that the file changed and not who did it.
- The daily clean-up goes by the records; a person's list only says what to show. `handoffs_send` starts off. A shared list can be read for 30 days after it ends, or until a new one starts.
- Each run has a random name. `where` takes `run` and `over`; `show`, `message` and `return` take `run`. Approvals are lifted only for the run that is called isolated. A run outside the sandbox ends the label of older runs, and while it goes on none is isolated. An agent in the sandbox returns its work through its launcher, with a note, `--changed`, `--test` and `--exit` only.
- While both people run freely and the sender chose Any assistant, the sender's agent in Terminal may send work back with `botrbac handoff again ID --note TEXT`, and nothing else in the command. The website decides, again inside the change. It counts as a message for the limit, the secrets check and the circle check. Between one person's own computers a person still says yes.
- Until a handoff is accepted, `free.where` is what the pairing says. The person who did not stop a shared list gets a notice in the Inbox.
