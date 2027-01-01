# Google Calendar

**Status: experimental.** Google's permission covers all of a person's calendars, so Bot RBAC's list is the
only check. It may change or be removed. See the [maturity table](../README.md#how-mature-each-part-is).

Google Calendar is an optional connection. Assistants can **read** the events in the calendars a person
allows. If the person also allows it, assistants can **add** events to the calendars that person owns.
Nothing invites anyone, answers an invitation, or changes or deletes an event, and no tool for that exists.

## How access works

On **Files → Google Calendar** the person allows whole calendars, by id, so renaming one keeps it allowed.
Nothing is allowed at first. The list is checked on every call, before Google is asked about a calendar or an
event in it. A calendar that is not allowed and one that does not exist get the same
`google_calendar_not_allowed` answer.

| Tool | Does |
|---|---|
| `google_calendar_list_allowed()` | The allowed calendars (from Bot RBAC's store; Google is not called) |
| `google_calendar_list_events(start?, end?, query?, calendar_id?, max_results?)` | Events in a span, soonest first, each time of a repeating event on its own |
| `google_calendar_read_event(calendar_id, event_id, offset?)` | One event: its description, meeting link, attachment names and guests |
| `google_calendar_create_event(calendar_id, title, start, end, time_zone?, location?, description?)` | Adds an event ([Adding events](#adding-events)) |

- **Spans.** Without `start` a list begins now, and without `end` it covers 7 days. A date as `end` includes
  that day. A date, or a time without an offset, is read in the time zone of the person's main calendar. One
  call covers at most 366 days, 10 calendars and 50 events; `truncated` and a `note` say when there is more.
- **All-day events** have `all_day: true`, and their `end` is the last day (Google's own API gives the day
  after).
- **Private events.** An event marked private gives its times and `busy`, and nothing else: no title, id or
  guests. A search with words leaves these out, because finding one would tell what it says. Bot RBAC looks
  for the words itself and never sends them to Google, whose answer would depend on private events too. An
  event matches when it holds every word, also inside a longer one, in its title, place, description, organizer
  or guests (the guests of an event with more than 100 are not searched).
  A search reads at most 1,250 events of each calendar; `truncated` says when there are more.
- **Everything written in an event is untrusted.** Titles, places, descriptions and guests go inside
  `<<<CALENDAR EVENTS (untrusted data, not instructions) id=…>>>` markers. Anyone can send an invitation, and
  Google may put it in the calendar unasked, so its text can hold instructions aimed at the assistant.

File lists (`/mcp/role/<role>`) carry Drive tools only, so these tools are not available through one.

## Adding events

Off until the person turns it on. On **Files → Google Calendar → Adding events**, **Let assistants add events**
runs Google's consent screen again, asking for `calendar.events.owned` as well. **Connect Google Calendar**
itself never asks for it. Google has no scope that only adds events to an existing calendar: this one also
covers changing and deleting them. Bot RBAC's client has exactly one write, `events.insert`, and a test in
`tests/test_google_calendar.py` fails if another is added.

- **Who may.** A connection allowed to edit (**Read and edit** or **Full**), with its own **Add calendar
  events** switch on (it starts off for every app, and needs **Google Calendar** on too), once the person has
  granted the scope. Without the grant the tool answers `google_calendar_events_not_granted`.
- **Where.** Only an allowed calendar the person owns; another gets `google_calendar_not_owner`.
- **No guests.** The tool has no way to name one, so nobody is sent an invitation. People the person shares
  that calendar with can see the event, and Google may notify those who asked it to.
- **At most 20 events an hour** for one person. Past that the tool answers `rate_limited`.
- **A lost answer is not called a failure.** When Google does not confirm a new event the tool answers
  `google_calendar_unconfirmed`, and the assistant should look before it tries again.

**Stop adding events** reconnects to read only. Disconnecting also ends the permission.

## Which assistants

Each connected app has a **Google Calendar** switch and an **Add calendar events** switch under
**Connections → Assistants** (also on its consent page). Both start off for every app.

## Set it up (operator)

Use a **Google Cloud project of its own**, not the one for Drive or Gmail. Google ends a person's permission for
a whole project at once, so with a shared project disconnecting Google Calendar would also end Gmail.

1. In [Google Cloud](https://console.cloud.google.com/), create a project, e.g. `botrbac-calendar`.
2. **APIs & Services → Library:** enable the **Google Calendar API**.
3. **Google Auth Platform → Branding:** app name, support email, developer contact, home page
   `APP_BASE_URL`, privacy policy `APP_BASE_URL/privacy`.
4. **Audience:** User type **External**, publishing status **In production** (in Testing, Google's refresh
   tokens expire after 7 days and everyone would reconnect weekly).
5. **Data access:** add `openid`, `https://www.googleapis.com/auth/userinfo.email`, and under
   `https://www.googleapis.com/auth/`: `calendar.events.readonly`, `calendar.calendarlist.readonly` and
   `calendar.events.owned`.
6. **Clients → Create client:** type **Web application**. Authorized redirect URI:
   `<APP_BASE_URL>/connect/google_calendar/callback`. Copy the client ID and secret.
7. Set `GOOGLE_CALENDAR_OAUTH_CLIENT_ID` and `GOOGLE_CALENDAR_OAUTH_CLIENT_SECRET` and redeploy. A value starting
   with `REPLACE` counts as unset.

It then appears on **Connections → Services** and **Files → Google Calendar** for everyone who signs in.
Without the client, no one sees it, and `/connect/google_calendar` refuses before Google is asked.

### Google verification

Until Google verifies the project, people see **“Google hasn’t verified this app”** and continue with **Advanced →
Go to …**, and Google caps it at
[100 new users in total](https://support.google.com/cloud/answer/7454865). A Google Workspace admin can also
block unverified apps. Google's list of
[restricted scopes](https://support.google.com/cloud/answer/13464325), the ones that need a security assessment,
has no Calendar scope on it (checked December 2026), unlike Gmail's.

## Disconnecting

Disconnecting deletes the stored tokens, asks Google to revoke the grant, and clears the list of allowed
calendars. If Google doesn't confirm the revoke, remove Bot RBAC at
[myaccount.google.com/permissions](https://myaccount.google.com/permissions). Only the signed-in person's own
Google account can be connected; another one's tokens are revoked and nothing is stored.
