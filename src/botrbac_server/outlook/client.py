"""Microsoft Graph for Outlook: the scopes, the few calls Bot RBAC makes, and the errors.

Connecting Outlook uses an app registration of its own (OUTLOOK_OAUTH_CLIENT_ID), apart
from OneDrive's: Microsoft puts every permission a person ever approved for an app on its
tokens, and OneDrive refuses a token that carries more than files. The sign-in flow itself
is the one OneDrive uses (`onedrive.client.OneDriveOAuth`).

Email and calendar are connected one by one. Their tokens may still carry both, for the same
reason, so both sets are accepted on either; what a connection may do is what the person
chose for it, which is all that is stored.

`Mail.Read` and `Calendars.Read` reach the whole mailbox and every calendar, so they are the
outer limit only: Bot RBAC's lists (chosen on Files) are the inner one. `Mail.ReadWrite` and
`Calendars.ReadWrite` are asked for only when the person lets assistants save drafts or add
events. Neither can send mail. Microsoft would let them change and delete; there is no call
here that does. The writes are: one new draft, one reply draft, one new event.
"""

import contextlib
import re
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any, Protocol
from urllib.parse import quote

import httpx

from ..httppool import SharedTransport
from ..jsontext import json_object
from ..onedrive.client import GRAPH, normalize_scopes

MAIL_READ, MAIL_WRITE = "mail.read", "mail.readwrite"
CALENDAR_READ, CALENDAR_WRITE = "calendars.read", "calendars.readwrite"

# Requested on the consent screen, for reading and with the one write the person allowed.
MAIL_SCOPES = ("Mail.Read", "User.Read", "offline_access")
DRAFT_SCOPES = ("Mail.ReadWrite", "User.Read", "offline_access")
CALENDAR_SCOPES = ("Calendars.Read", "User.Read", "offline_access")
EVENT_SCOPES = ("Calendars.ReadWrite", "User.Read", "offline_access")
# A token carrying anything outside this (Mail.Send, an ".All" or ".Shared" an organization's
# admin granted) is refused and not stored.
ALLOWED_SCOPES: frozenset[str] = frozenset(
    {
        MAIL_READ,
        MAIL_WRITE,
        CALENDAR_READ,
        CALENDAR_WRITE,
        "user.read",
        "offline_access",
        "openid",
        "profile",
        "email",
    }
)

# A message, conversation, folder, calendar or event id: Graph's are URL-safe base64, with
# "=" at the end of some. Nothing that could change a path or close a quoted string.
_ID = re.compile(r"[A-Za-z0-9_=-]{1,512}")
_LINK = re.compile(r"https://outlook\.(live|office|office365|cloud\.microsoft)(\.(com|us))?/")
MESSAGE_SUMMARY = (
    "id,parentFolderId,conversationId,receivedDateTime,subject,from,toRecipients,ccRecipients,"
    "bodyPreview,webLink"
)
MESSAGE_FULL = f"{MESSAGE_SUMMARY},replyTo,body"
FOLDER_FIELDS = "id,displayName,parentFolderId,childFolderCount"
EVENT_SUMMARY = (
    "id,subject,start,end,isAllDay,isCancelled,sensitivity,location,organizer,attendees,"
    "bodyPreview,webLink"
)
EVENT_FULL = f"{EVENT_SUMMARY},body"
CALENDAR_FIELDS = "id,name,canEdit,isDefaultCalendar,owner"
# Folders the settings page lists at most, and the calls it makes to find them.
MAX_FOLDERS = 300
MAX_FOLDER_CALLS = 40
# Pages of one list that are followed.
MAX_PAGES = 20
# Requests Graph takes in one batch.
MAX_BATCH = 20


class OutlookApiError(Exception):
    """A Microsoft Graph call for Outlook failed."""

    def __init__(self, status: int, code: str = "") -> None:
        super().__init__(f"Microsoft Graph returned {status} {code}".strip())
        self.status = status
        self.code = code


class OutlookNotFoundError(OutlookApiError):
    """Not found, or a request Graph could not read (400)."""


class OutlookUnauthorizedError(OutlookApiError):
    """The access token is no longer valid (expired or revoked)."""


class OutlookForbiddenError(OutlookApiError):
    """403: this token may not make the call."""


class OutlookRateLimitedError(OutlookApiError):
    """429: too many calls."""


def scopes_acceptable(granted: Iterable[str], read: str, write: str) -> bool:
    """The token can read (or read and write) what the connection is for, and nothing
    beyond what Bot RBAC asks for."""
    names = normalize_scopes(granted)
    return bool(names & {read, write}) and names <= ALLOWED_SCOPES


def valid_id(raw: object) -> str | None:
    """An Outlook id, or None."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    return text if _ID.fullmatch(text) else None


class OutlookApi(Protocol):
    def close(self) -> None: ...
    def me(self) -> dict[str, Any]: ...
    def folders(self, names: list[str]) -> dict[str, dict[str, Any]]: ...
    def folder_tree(self, closed: set[str]) -> list[dict[str, Any]]: ...
    def list_messages(self, folder_id: str, query: str, limit: int) -> dict[str, Any]: ...
    def newest_message(self, folder_id: str) -> dict[str, Any] | None: ...
    def message(self, message_id: str) -> dict[str, Any]: ...
    def conversation(self, conversation_id: str, most: int) -> tuple[list[Any], bool]: ...
    def create_draft(self, message: dict[str, Any]) -> dict[str, Any]: ...
    def create_reply(self, message_id: str, text: str, reply_all: bool) -> dict[str, Any]: ...
    def calendars(self) -> list[Any]: ...
    def calendar(self, calendar_id: str) -> dict[str, Any]: ...
    def calendar_view(
        self, calendar_id: str, start: datetime, end: datetime, most: int, ids_only: bool = False
    ) -> tuple[list[Any], bool]: ...
    def event(self, calendar_id: str, event_id: str) -> dict[str, Any]: ...
    def create_event(self, calendar_id: str, event: dict[str, Any]) -> dict[str, Any]: ...


# Connections to graph.microsoft.com for Outlook, shared by every HttpOutlookApi.
_POOL = SharedTransport("outlook")


class HttpOutlookApi:
    """Microsoft Graph with one access token, limited to the signed-in person's own mailbox."""

    def __init__(
        self, access_token: str, timeout: float = 20, transport: httpx.BaseTransport | None = None
    ) -> None:
        self._client = httpx.Client(
            base_url=GRAPH,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Accept": "application/json",
                # Ids that stay the same when a message is moved, and times in UTC.
                "Prefer": 'IdType="ImmutableId", outlook.timezone="UTC"',
            },
            timeout=timeout,
            transport=transport or _POOL,
        )

    def close(self) -> None:
        self._client.close()

    def _ask(
        self, method: str, path: str, params: Any = None, json: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        try:
            resp = self._client.request(
                method, path, params=params, json=json, follow_redirects=False
            )
        except httpx.HTTPError as exc:
            raise OutlookApiError(0, "unreachable") from exc
        data: Any = None
        with contextlib.suppress(ValueError):
            data = json_object(resp.content)
        if resp.status_code in (200, 201):
            if not isinstance(data, dict):
                raise OutlookApiError(resp.status_code, "bad_response")
            return data
        raise _error(resp.status_code, data)

    def _get(self, path: str, params: Any = None) -> dict[str, Any]:
        return self._ask("GET", path, params)

    def _pages(self, path: str, params: dict[str, Any], most: int) -> tuple[list[Any], bool]:
        """Up to `most` items of a list, and whether there are more. A next page is only
        followed back to Graph: the access token is sent with it."""
        out: list[Any] = []
        page = self._get(path, params)
        for _ in range(MAX_PAGES):
            value = page.get("value")
            out += value if isinstance(value, list) else []
            following = page.get("@odata.nextLink")
            if not following or len(out) >= most:
                return out[:most], bool(following) or len(out) > most
            if not isinstance(following, str) or not following.startswith(GRAPH + "/"):
                raise OutlookApiError(0, "bad_next_link")
            page = self._get(following)
        return out[:most], True

    def me(self) -> dict[str, Any]:
        return self._get("/me", {"$select": "id,displayName,mail,userPrincipalName"})

    # ---- mail ------------------------------------------------------------------------

    def folders(self, names: list[str]) -> dict[str, dict[str, Any]]:
        """Folders by id or by Outlook's own fixed name ("inbox"), in one call. One that
        does not exist is left out; any other failure is raised."""
        found: dict[str, dict[str, Any]] = {}
        for at in range(0, len(names), MAX_BATCH):
            part = names[at : at + MAX_BATCH]
            answer = self._ask(
                "POST",
                "/$batch",
                json={
                    "requests": [
                        {
                            "id": str(n),
                            "method": "GET",
                            "url": f"/me/mailFolders/{quote(name, safe='=')}"
                            f"?$select={FOLDER_FIELDS}",
                            "headers": {"Prefer": 'IdType="ImmutableId"'},
                        }
                        for n, name in enumerate(part)
                    ]
                },
            )
            raw = answer.get("responses")
            rows = {str(r.get("id")): r for r in raw or [] if isinstance(r, dict)}
            for n, name in enumerate(part):
                row = rows.get(str(n)) or {}
                status, body = row.get("status"), row.get("body")
                if status == 200 and isinstance(body, dict):
                    found[name] = body
                elif status not in (400, 404):
                    raise _error(status if isinstance(status, int) else 0, body)
        return found

    def folder_tree(self, closed: set[str]) -> list[dict[str, Any]]:
        """The mailbox's folders, each after the one it is in, with its `path`. Nothing
        inside a folder in `closed` is looked up."""
        out: list[dict[str, Any]] = []
        calls = 0

        def walk(path: str, names: tuple[str, ...]) -> None:
            nonlocal calls
            if calls >= MAX_FOLDER_CALLS or len(out) >= MAX_FOLDERS:
                return
            calls += 1
            rows, _more = self._pages(path, {"$top": 100, "$select": FOLDER_FIELDS}, MAX_FOLDERS)
            for row in rows:
                folder_id = valid_id(row.get("id")) if isinstance(row, dict) else None
                if folder_id is None or folder_id in closed or len(out) >= MAX_FOLDERS:
                    continue
                here = (*names, " ".join(str(row.get("displayName") or "").split())[:200])
                out.append({**row, "path": " / ".join(here)})
                if row.get("childFolderCount"):
                    walk(f"/me/mailFolders/{quote(folder_id, safe='=')}/childFolders", here)

        walk("/me/mailFolders", ())
        return out

    def list_messages(self, folder_id: str, query: str, limit: int) -> dict[str, Any]:
        """The newest messages directly in one folder. The folder is in the address, apart
        from the query, so no query can widen it."""
        params: dict[str, Any] = {"$top": max(1, min(limit, 100)), "$select": MESSAGE_SUMMARY}
        if query:
            # Graph takes the whole search in double quotes; one inside it is escaped.
            # Results come newest first, and it takes no $orderby.
            escaped = query.replace("\\", "\\\\").replace('"', '\\"')
            params["$search"] = f'"{escaped}"'
        else:
            params["$orderby"] = "receivedDateTime desc"
        return self._get(f"/me/mailFolders/{quote(folder_id, safe='=')}/messages", params)

    def newest_message(self, folder_id: str) -> dict[str, Any] | None:
        """The id of the newest message directly in one folder, and when it came."""
        rows = self._get(
            f"/me/mailFolders/{quote(folder_id, safe='=')}/messages",
            {
                "$top": 1,
                "$select": "id,parentFolderId,receivedDateTime",
                "$orderby": "receivedDateTime desc",
            },
        ).get("value")
        return rows[0] if isinstance(rows, list) and rows and isinstance(rows[0], dict) else None

    def message(self, message_id: str) -> dict[str, Any]:
        return self._get(
            f"/me/messages/{quote(message_id, safe='=')}",
            {"$select": MESSAGE_FULL, "$expand": "attachments($select=id,name,contentType,size)"},
        )

    def conversation(self, conversation_id: str, most: int) -> tuple[list[Any], bool]:
        """The ids and folders of a conversation's messages: no headers or bodies, so
        nothing of a message in a folder that is not allowed is fetched."""
        if valid_id(conversation_id) != conversation_id:
            raise OutlookNotFoundError(400, "bad_id")
        params = {
            "$filter": f"conversationId eq '{conversation_id}'",
            "$select": "id,parentFolderId,receivedDateTime",
            "$top": 100,
        }
        return self._pages("/me/messages", params, most)

    def create_draft(self, message: dict[str, Any]) -> dict[str, Any]:
        """One new message, left in Drafts."""
        return self._ask("POST", "/me/messages", json=message)

    def create_reply(self, message_id: str, text: str, reply_all: bool) -> dict[str, Any]:
        """A reply left in Drafts, in its conversation. Microsoft addresses it: to the
        message's Reply-To or sender, and with `reply_all` its other recipients."""
        action = "createReplyAll" if reply_all else "createReply"
        return self._ask(
            "POST",
            f"/me/messages/{quote(message_id, safe='=')}/{action}",
            json={"message": {"body": {"contentType": "text", "content": text}}},
        )

    # ---- calendar --------------------------------------------------------------------

    def calendars(self) -> list[Any]:
        return self._pages("/me/calendars", {"$top": 100, "$select": CALENDAR_FIELDS}, 200)[0]

    def calendar(self, calendar_id: str) -> dict[str, Any]:
        return self._get(
            f"/me/calendars/{quote(calendar_id, safe='=')}", {"$select": CALENDAR_FIELDS}
        )

    def calendar_view(
        self, calendar_id: str, start: datetime, end: datetime, most: int, ids_only: bool = False
    ) -> tuple[list[Any], bool]:
        """One calendar's events between two times, soonest first, each time a repeated
        event happens as one of its own."""
        params = {
            "startDateTime": start.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "endDateTime": end.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "$orderby": "start/dateTime",
            "$top": min(most, 500),
            "$select": "id" if ids_only else EVENT_SUMMARY,
        }
        path = f"/me/calendars/{quote(calendar_id, safe='=')}/calendarView"
        return self._pages(path, params, most)

    def event(self, calendar_id: str, event_id: str) -> dict[str, Any]:
        return self._get(
            f"/me/calendars/{quote(calendar_id, safe='=')}/events/{quote(event_id, safe='=')}",
            {"$select": EVENT_FULL},
        )

    def create_event(self, calendar_id: str, event: dict[str, Any]) -> dict[str, Any]:
        """One new event in one calendar."""
        return self._ask("POST", f"/me/calendars/{quote(calendar_id, safe='=')}/events", json=event)


def _error(status: int, data: object) -> OutlookApiError:
    error = data.get("error") if isinstance(data, dict) else None
    code = str(error.get("code") or "")[:60] if isinstance(error, dict) else ""
    kinds: dict[int, type[OutlookApiError]] = {
        400: OutlookNotFoundError,
        404: OutlookNotFoundError,
        401: OutlookUnauthorizedError,
        403: OutlookForbiddenError,
        429: OutlookRateLimitedError,
    }
    return kinds.get(status, OutlookApiError)(status, code)


def web_link(item: dict[str, Any]) -> str | None:
    """Where the person opens a message or event in Outlook, as Microsoft gave it."""
    link = item.get("webLink")
    if isinstance(link, str) and _LINK.match(link):
        return link[:2000]
    return None


def person(raw: object) -> str:
    """`Name <address>` for one of Graph's recipients, on one line."""
    about = raw.get("emailAddress") if isinstance(raw, dict) else None
    if not isinstance(about, dict):
        return ""
    name = " ".join(str(about.get("name") or "").split())[:200]
    address = " ".join(str(about.get("address") or "").split())[:320]
    if name and address and name != address:
        return f"{name} <{address}>"
    return address or name


def people(raw: object) -> list[str]:
    return [p for p in map(person, raw if isinstance(raw, list) else []) if p]


def address_of(raw: object) -> str:
    about = raw.get("emailAddress") if isinstance(raw, dict) else None
    return str(about.get("address") or "").strip() if isinstance(about, dict) else ""
