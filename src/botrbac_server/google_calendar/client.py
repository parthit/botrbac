"""Google Calendar API: the OAuth scopes, and the few calls Bot RBAC makes.

Connecting is its own Google OAuth flow with an OAuth client of its own
(GOOGLE_CALENDAR_OAUTH_CLIENT_ID), apart from sign-in, Drive and Gmail. Google has no scope
for some calendars only, so what is asked for reaches the events of all of them: Bot RBAC's
allowlist (chosen on Files → Google Calendar) is the limit assistants are held to.

A person who chooses "Let assistants add events" is also asked for `calendar.events.owned`,
the narrowest scope that can add an event to a calendar they already have. Google lets it
change and delete events too; Bot RBAC has no call that does. The only write here is
`create_event`, which refuses guests and tells Google to notify nobody.
"""

import contextlib
import re
from typing import Any, Protocol
from urllib.parse import quote

import httpx

from ..gmail.client import GoogleOAuth, _error_code
from ..httppool import SharedTransport

API_BASE = "https://www.googleapis.com"

EVENTS_READ_SCOPE = "https://www.googleapis.com/auth/calendar.events.readonly"
# The names of the person's calendars, to choose from.
LIST_SCOPE = "https://www.googleapis.com/auth/calendar.calendarlist.readonly"
# Adding events to calendars the person owns. Asked for only on "Let assistants add events".
EVENTS_WRITE_SCOPE = "https://www.googleapis.com/auth/calendar.events.owned"
# openid and email say whose calendars these are, which must be the signed-in person's.
SCOPES: tuple[str, ...] = ("openid", "email", EVENTS_READ_SCOPE, LIST_SCOPE)
EVENT_SCOPES: tuple[str, ...] = (*SCOPES, EVENTS_WRITE_SCOPE)
# A token carrying anything outside this is refused, revoked and not stored.
ALLOWED_SCOPES: frozenset[str] = frozenset(
    {*EVENT_SCOPES, "https://www.googleapis.com/auth/userinfo.email"}
)

# A calendar's id looks like an address ("name@example.com", "…@group.calendar.google.com",
# "en.usa#holiday@group.v.calendar.google.com"). The "@" also keeps out "primary" and "..".
_CALENDAR_ID = re.compile(r"[\w.!#$%&'*+=^`{|}~-]{1,200}@[A-Za-z0-9.-]{1,100}", re.ASCII)
_EVENT_ID = re.compile(r"[A-Za-z0-9_-]{1,1024}")

# What a list of events holds: no description and no guest but the person themselves.
_LIST_FIELDS = (
    "timeZone,nextPageToken,items(id,status,summary,location,start,end,visibility,"
    "transparency,recurringEventId,htmlLink,attendees(self,responseStatus))"
)
# The same with the words a search looks through, and the guests it reads of one event.
_SEARCH_FIELDS = _LIST_FIELDS.replace(
    "attendees(self,responseStatus)",
    "description,organizer(displayName,email),attendees(self,responseStatus,displayName,email)",
)
_SEARCH_GUESTS = 100


class CalendarApiError(Exception):
    """A Google Calendar API call failed."""

    def __init__(self, status: int, code: str = "") -> None:
        super().__init__(f"Google Calendar returned {status} {code}".strip())
        self.status = status
        self.code = code


class CalendarNotFoundError(CalendarApiError):
    """Not found, or an id or value Google could not read."""


class CalendarUnauthorizedError(CalendarApiError):
    """The access token is no longer valid (revoked at Google, or expired)."""


class CalendarForbiddenError(CalendarApiError):
    """403: this token may not make the call (a missing scope, or the API is off)."""


class CalendarRateLimitedError(CalendarApiError):
    """Too many calls."""


def scopes_acceptable(granted: set[str]) -> bool:
    """Google granted reading events and listing calendars, and nothing outside ALLOWED_SCOPES."""
    return {EVENTS_READ_SCOPE, LIST_SCOPE} <= granted and granted <= ALLOWED_SCOPES


def can_add_events(granted: set[str]) -> bool:
    return scopes_acceptable(granted) and EVENTS_WRITE_SCOPE in granted


def valid_calendar_id(raw: object) -> str | None:
    text = raw.strip() if isinstance(raw, str) else ""
    return text if _CALENDAR_ID.fullmatch(text) else None


def valid_event_id(raw: object) -> str | None:
    text = raw.strip() if isinstance(raw, str) else ""
    return text if _EVENT_ID.fullmatch(text) else None


class CalendarOAuth(GoogleOAuth):
    """Connect Google Calendar."""

    def authorization_url(self, state: str, login_hint: str, events: bool = False) -> str:
        """Google's consent screen: reading events, and with `events` adding them too."""
        return self.consent_url(state, login_hint, EVENT_SCOPES if events else SCOPES)


class CalendarApi(Protocol):
    def close(self) -> None: ...
    def email(self) -> dict[str, Any]: ...
    def calendars(self, page_token: str = "") -> dict[str, Any]: ...
    def calendar(self, calendar_id: str) -> dict[str, Any]: ...
    def events(
        self,
        calendar_id: str,
        start: str,
        end: str,
        words: bool,
        max_results: int,
        page_token: str = "",
    ) -> dict[str, Any]: ...
    def event(self, calendar_id: str, event_id: str) -> dict[str, Any]: ...
    def create_event(self, calendar_id: str, event: dict[str, Any]) -> dict[str, Any]: ...


# Connections to www.googleapis.com, shared by every HttpCalendarApi (httppool.py).
_POOL = SharedTransport()


class HttpCalendarApi:
    """Google Calendar's REST API with one OAuth 2.0 access token."""

    def __init__(self, access_token: str, timeout: float = 20) -> None:
        self._client = httpx.Client(
            base_url=API_BASE,
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=timeout,
            transport=_POOL,
        )

    def close(self) -> None:
        self._client.close()

    def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            resp = self._client.get(path, params=params)
        except httpx.HTTPError as exc:
            raise CalendarApiError(0, "unreachable") from exc
        return self._answer(resp)

    def _answer(self, resp: httpx.Response) -> dict[str, Any]:
        # Every failure is a CalendarApiError; a raw network error would surface as a 500.
        data: Any = None
        with contextlib.suppress(ValueError):
            data = resp.json()
        if resp.status_code == 200:
            if not isinstance(data, dict):
                raise CalendarApiError(200, "bad_response")
            return data
        code = _error_code(data)
        if resp.status_code in (400, 404, 410):
            raise CalendarNotFoundError(resp.status_code, code)
        if resp.status_code == 401:
            raise CalendarUnauthorizedError(401, code)
        if resp.status_code == 429 or code in (
            "rateLimitExceeded",
            "userRateLimitExceeded",
            "quotaExceeded",
        ):
            raise CalendarRateLimitedError(resp.status_code, code)
        if resp.status_code == 403:
            raise CalendarForbiddenError(403, code)
        raise CalendarApiError(resp.status_code, code)

    def email(self) -> dict[str, Any]:
        """Whose token this is: {"email": …, "email_verified": …}."""
        return self._get("/oauth2/v3/userinfo")

    def calendars(self, page_token: str = "") -> dict[str, Any]:
        params = {
            "maxResults": 250,
            "showHidden": "true",
            "fields": "nextPageToken,items(id,summary,summaryOverride,primary,accessRole)",
        }
        if page_token:
            params["pageToken"] = page_token
        return self._get("/calendar/v3/users/me/calendarList", params)

    def calendar(self, calendar_id: str) -> dict[str, Any]:
        """One calendar in the person's list; "primary" is their own."""
        return self._get(f"/calendar/v3/users/me/calendarList/{quote(calendar_id, safe='')}")

    def events(
        self,
        calendar_id: str,
        start: str,
        end: str,
        words: bool,
        max_results: int,
        page_token: str = "",
    ) -> dict[str, Any]:
        """Events between two times, soonest first, a repeating one once for each time.
        `words`: with what a search looks through. Google is never given the search itself:
        it would match private events too, and how much it then answers would tell."""
        params = {
            "timeMin": start,
            "timeMax": end,
            "singleEvents": "true",
            "orderBy": "startTime",
            "maxResults": max_results,
            # More guests than this and Google gives the person's own entry alone.
            "maxAttendees": _SEARCH_GUESTS if words else 1,
            "fields": _SEARCH_FIELDS if words else _LIST_FIELDS,
        }
        if page_token:
            params["pageToken"] = page_token
        return self._get(f"/calendar/v3/calendars/{quote(calendar_id, safe='')}/events", params)

    def event(self, calendar_id: str, event_id: str) -> dict[str, Any]:
        path = f"/calendar/v3/calendars/{quote(calendar_id, safe='')}/events"
        return self._get(f"{path}/{quote(event_id, safe='')}")

    def create_event(self, calendar_id: str, event: dict[str, Any]) -> dict[str, Any]:
        """events.insert: one new event. The one write Bot RBAC makes to Google Calendar;
        no call here changes or deletes an event."""
        if "attendees" in event:
            raise ValueError("Bot RBAC never invites anyone")
        path = f"/calendar/v3/calendars/{quote(calendar_id, safe='')}/events"
        try:
            resp = self._client.post(path, params={"sendUpdates": "none"}, json=event)
        except httpx.HTTPError as exc:
            raise CalendarApiError(0, "unreachable") from exc
        return self._answer(resp)
