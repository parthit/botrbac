"""Outlook: assistants read the mail in the folders and the events in the calendars a person
allowed. If the person allows it too, they save drafts and add events.

Tier: Experimental (new or off by default; may change or be removed). Docs: docs/outlook.md.
Offered to everyone who signs in, once the Outlook app registration is configured. Email and
calendar are two connections: each asks Microsoft only for its own permission.

- `client.py`    the Microsoft Graph calls, the scopes, and the errors
- `account.py`   what both share: the stored connection, renewing it, and the refusals
- `mail.py`      `OutlookService`: the folder allowlist, its checks, reading and drafts
- `calendar.py`  `OutlookCalendarService`: the calendar allowlist, its checks and events

The MCP tools are in `tools/outlook.py` and the dashboard pages in `pages/outlook.py`.
Import from the modules; nothing is re-exported here.
"""
