# Hours

Let an assistant use something only at set times. Your Grok may use one API key from 05:00 to 05:05, say,
and is refused the rest of the day.

You set hours in **Connections → Hours**. Each rule says three things:

| | Choices |
| --- | --- |
| **Who** | One connected assistant |
| **What** | One Vault item (a stored value, or an API key it uses and never sees), one part (Files, Mailbox, Files shared with me, X, Gmail, API keys, Vault), or Everything |
| **When** | From and until, on the clock of a time zone. Every day, weekdays, weekends, one weekday, or one day only |

## Example: an account for five minutes a day

To let Grok use an account from 05:00 to 05:05 and at no other time:

1. Save that account's API key in the [Vault](vault.md) with **Use it for API calls, never read it**
   ([Keys](keys.md), which the server has to have turned on). Grok then never holds the key, so it has
   nothing left to use at 05:06.
2. In **Connections → Assistants**, tick **Use API keys, never see them** for Grok. For the key to be
   Grok's alone, choose only Grok under **Who can use** on the item.
3. In **Connections → Hours**, choose Grok, the key, 05:00, 05:05 and **Every day**.

If the account has a password and no API key, save it as an item assistants **read**. The hours then say
when Grok may read it, but once read it stays in Grok's hands: see
[What hours do not do](#what-hours-do-not-do).

Bot RBAC does not start the assistant. Schedule that in the assistant's own app, for a moment after
the hours open.

## Example: a payment card, a few times

A card number an assistant has read keeps working after the hours close and after the reads run out. So
hand over a number that is itself limited, not the card in your wallet:

1. Get a virtual card with its own spending limit or a single use. Some banks offer them, and so does
   Link, Stripe's wallet: its [Link CLI](https://github.com/stripe/link-cli) lets an agent ask for a card
   for one purchase, which you approve on your phone. An agent that can run that tool needs nothing from
   the Vault.
2. Otherwise save the virtual card in the [Vault](vault.md) as an item assistants **read**, and set **Reads
   allowed** to how many times. After the last one the number is erased from the Vault.
3. Tick **Vault** for the assistant, choose only it under **Who can read**, and add hours for the item.

Hours and reads both have to allow it. A try outside the hours uses up no read.

## How the rules work

- **Hours only narrow.** They turn nothing on: the assistant still needs its access level, its switch and
  the item. The list says so when something is still off.
- **No hours means any time.** So removing the last hours for something lets the assistant use it at any
  time again. To stop it instead, switch the part off or disconnect the assistant.
- **Several hours for the same thing add up**: it is open while any of them is.
- **Everything around it has to be open too.** With hours on a key and on all API keys, both must be open.
- **The end is outside.** 05:00 to 05:05 means from 05:00:00 up to 05:05:00.
- **Until before From runs past midnight.** 23:00 to 01:00 on Fridays ends on Saturday at 01:00.
- **Clock changes** neither skip an opening nor give it twice. If 02:00 does not exist that night, it opens
  when the clock jumps; if 01:00 comes twice, it opens the first time.
- **Other assistants are not affected.** Hours belong to one connection. An assistant you disconnect and
  connect again is a new connection with no hours: set them again.

An assistant can have at most 20 hours. One connected through a [file list](roles.md) can have them for
Everything, Files and Mailbox.

## What the assistant sees

Its tools stay listed while they are closed, because many apps read the list once. A call outside the hours
is refused and shown on **Activity**:

```json
{"error": "outside_hours", "retryable": true, "action": "retry_later",
 "hours": ["05:00–05:05, every day (America/New_York)"],
 "opens_at": "2027-01-06T10:00:00+00:00", "message": "…"}
```

`opens_at` is in UTC. After a one-day rule is over there is no `opens_at`, and `retryable` is false.
`keys_list` and `vault_list` still name a closed item, with `open_now: false` and the same two fields.
`list_allowed` leaves closed services out and names them under `closed_now`; with hours on Everything it is
refused too.

## What hours do not do

- **They do not take back what was already read.** A Vault value or a file read at 05:01 is still in the
  assistant's context at 05:06. An API key it uses and never sees does not have this problem.
- **They do not undo or stop a call.** Each call is checked when it starts, so one made at 05:04:59 finishes.
- **They do not cover another assistant.** If a second assistant may use the same key at any time, the first
  can ask it through the Mailbox.
- **They do not reach computers under [Terminal](terminal.md)** or the server's `API_TOKENS`, which are not
  connected assistants.

The times go by the server's clock. If the saved hours are missing or cannot be read, the assistant can use
nothing until you clear them on the Hours tab.
