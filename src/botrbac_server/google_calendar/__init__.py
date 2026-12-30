"""Google Calendar: assistants read events in the calendars a person allowed, and may add new
events, inviting nobody, once the person lets them.

Tier: Experimental (new or off by default; may change or be removed). Docs:
docs/google-calendar.md. Offered to everyone who signs in, once its OAuth client is configured.

- `service.py`  `CalendarService`: the calendar allowlist, the checks and what each tool returns
- `client.py`   the Google Calendar API calls, OAuth, and the errors

The MCP tools are in `tools/google_calendar.py` and the dashboard pages in
`pages/google_calendar.py`. Import from the modules; nothing is re-exported here.
"""
