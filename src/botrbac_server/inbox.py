"""The Inbox: everything waiting for the person, gathered from the pages that own it.

Nothing here decides anything. Each item points back to the page that already handles it
(Requests, Sharing, Mailbox, Sharing › Shared with me), so the checks those pages
make stay the only way to approve, deny or save. The Inbox adds one thing of its own:
which items this person has read, kept on the server so it is the same on every device.

Read and unread, in short:

- An item that needs a decision (an access request, a request from a paired person, a
  pairing waiting for this person's approval) is unread until it is decided. Marking it
  read does nothing, so it cannot be lost that way.
- Mail and files sent to the person are unread until opened. A conversation that gets a new
  message is unread again (its version is the time of its latest message).
- Decided requests are history: listed under All, never unread unless marked unread.
- A nudge (a request or plan gone quiet) and a wake-up that stopped working are unread
  until opened. A nudge is unread again each time it has been quiet for as long once more.

Text in an item can come from an assistant or from another person (a request's reason, a
message, a file's name). It is kept as plain text here and the template escapes it; nothing
from it becomes a link.
"""

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from .humanize import parse_ts, requester_label, when

# Where this person's read marks live (on their own per-person store).
READ_KEY = "inbox:read"
# Marks for items that are gone are dropped on each write; this bounds the rest.
READ_MAX = 500
# A mark outlives every item it can be about: requests expire within weeks, mail in 14
# days, files within days.
READ_TTL = 90 * 24 * 3600
# What a mark says when the person chose "Mark unread".
FORCED_UNREAD = "!"
# Decided requests shown under All, per kind.
HISTORY = 20
# The latest message of a conversation, as much as the Inbox shows.
QUOTE_CHARS = 400
# A request or a plan between two of this person's assistants that has not moved for this
# long is a nudge. Reading it puts it off: it is unread again after as long once more.
QUIET_AFTER = 3 * 24 * 3600
# A plan where no step can start says so sooner: only a person or an assistant stepping
# in moves it. The hour leaves the other assistant time to do that first.
STUCK_AFTER = 3600


@dataclass
class InboxItem:
    key: str
    kind: str
    title: str
    # One line under the title: what kind of thing this is.
    kind_label: str
    at: str
    href: str
    href_label: str
    # Needs a decision from this person.
    waiting: bool = False
    # Unread until opened at this version (mail and files). Requests and pairings are
    # unread while they wait instead.
    fresh: bool = False
    version: str = ""
    status: str = ""
    status_class: str = ""
    summary: str = ""
    facts: list[tuple[str, Any]] = field(default_factory=list)
    quote: str = ""
    quote_label: str = ""
    # An access request whose one-click Approve and Deny the Requests page also offers.
    request: Any = None
    # The access request itself while it waits: several can be ticked and denied together.
    asked: Any = None
    # Who asked, as Approve and Deny name them.
    who: str = ""
    # A limit that ran out (limits.py): what its two buttons send.
    limit: Mapping[str, Any] | None = None
    # A handoff whose limit ran out: its id, and what the button that goes on says.
    handoff: Mapping[str, str] | None = None
    # What the one-click Approve asks before it allows `request`'s item.
    unread: bool = False


def _sort_key(item: InboxItem) -> float:
    moment = parse_ts(item.at)
    return moment.timestamp() if moment is not None else 0.0


def _clip(text: Any, limit: int) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[:limit].rstrip() + "…"


# ---- what goes in -------------------------------------------------------------------


def request_items(requests: Iterable[Any], apps: Mapping[str, str]) -> list[InboxItem]:
    """Access requests from assistants (access.AccessRequest)."""
    from .rendering import quoted_words, tool_label  # rendering imports the page helpers

    out: list[InboxItem] = []
    history = 0
    for r in requests:
        pending = r.status == "pending"
        if not pending:
            history += 1
            if history > HISTORY:
                continue
        who = requester_label(r, apps)
        source = "OneDrive" if r.is_onedrive else "Google Drive"
        thing = "a OneDrive item" if r.is_onedrive else "a file"
        # Only a name the service gave us is shown as the item's name. An assistant's
        # description (request_access, or a refused file it described afterwards) is its
        # own unchecked words, and is labelled as such.
        described = bool(r.description) and not r.file_name
        if r.file_name:
            quoted = f"“{r.file_name}”"
            item_fact: tuple[str, Any] = ("Item", f"{r.file_name} ({source})")
        elif described:
            quoted = f"{thing} it describes as {quoted_words(r.description)}"
            item_fact = ("The assistant says it is", f"{r.description} ({source})")
        else:
            quoted = "a OneDrive item" if r.is_onedrive else "an unnamed file"
            item_fact = ("Item", f"{quoted} ({source})")
        status, css = {
            "pending": ("Waiting for you", "pending"),
            "approved": ("Approved", "ok"),
        }.get(r.status, ("Denied", "bad"))
        # The same facts, in the same order, as on the request's own page.
        facts: list[tuple[str, Any]] = [
            ("Assistant", who),
            item_fact,
            ("Asked to", tool_label(r.tool)),
            ("Asked", when(r.created_at)),
        ]
        if not pending and r.decided_at:
            facts.append(("Decided", when(r.decided_at)))
        item = InboxItem(
            key=f"request:{r.id}",
            kind="request",
            title=f"{who} {'asks' if pending else 'asked'} for {quoted}",
            kind_label=f"Access request · {source}",
            at=r.created_at,
            href=f"/requests/{r.id}",
            href_label="Review" if pending else "Open on Requests",
            waiting=pending,
            version=r.status,
            status=status,
            status_class=css,
            summary=(
                "An assistant asked for something that was not on your Allowed list, "
                "and was refused."
                if pending
                else "You decided this request."
            ),
            facts=facts,
            quote=_clip(r.reason, QUOTE_CHARS) if r.tool == "request_access" else "",
            quote_label="In the assistant’s words (not checked by Bot RBAC)",
            who=who,
        )
        mime = getattr(r, "mime_type", None)
        if mime and not r.is_onedrive:
            facts.insert(2, ("Type", _type_label(mime)))
        if pending:
            item.asked = r
        # Same rule as the Requests page (AccessRequest.one_click).
        if pending and r.one_click:
            item.request = r
        out.append(item)
    return out


def _type_label(mime: str) -> str:
    # Imported here: pages.common is the dashboard's, and this module stays importable alone.
    from .pages.common import describe_mime

    return describe_mime(mime)


def _peer_what(r: Any) -> str:
    if r.kind == "describe":
        return "something they described"
    if r.kind == "edit":
        return f"edit access to “{r.item_name or 'an item'}”"
    return f"more time on “{r.item_name or 'an item'}”"


def peer_items(pending: Iterable[Any], decided: Iterable[Any]) -> list[InboxItem]:
    """Requests from people this person is paired with (peer_requests.PeerRequest)."""
    out: list[InboxItem] = []
    for r in [*pending, *list(decided)[:HISTORY]]:
        waiting = r.status == "pending"
        status, css = {
            "pending": ("Waiting for you", "pending"),
            "approved": ("Approved", "ok"),
        }.get(r.status, ("Denied", "bad"))
        out.append(
            InboxItem(
                key=f"peer:{r.id}",
                kind="peer",
                title=f"{r.requester} {'asks' if waiting else 'asked'} for {_peer_what(r)}",
                kind_label="Request from a paired person",
                at=r.created_at,
                href=f"/requests/peer/{r.id}",
                href_label="Approve or deny" if waiting else "Open",
                waiting=waiting,
                version=r.status,
                status=status,
                status_class=css,
                summary="Only you see this request. No assistant on either side can read it.",
                facts=[("From", r.requester), ("Asked", when(r.created_at))],
                quote=_clip(r.text, QUOTE_CHARS) if r.kind == "describe" else "",
                quote_label=f"In {r.requester}’s words",
            )
        )
    return out


# Per state of a question (asks.Asks.views): the pill, and whether it is the person's turn.
_ASK_STATUS = {
    "held": ("To check", "pending"),
    "waiting": ("Waiting for them", "pending"),
    "asked": ("Waiting for you", "pending"),
    "approved": ("Waiting for your assistant", "pending"),
    "drafted": ("To check", "pending"),
    "answered": ("Answered", "ok"),
    "declined": ("Denied", "bad"),
}


def ask_items(asks: Iterable[Mapping[str, Any]]) -> list[InboxItem]:
    """Questions between this person and people they are paired with (asks.py)."""
    out: list[InboxItem] = []
    for ask in asks:
        who, state = ask["person"], ask["status"]
        status, css = _ASK_STATUS[state]
        theirs = ask["asked_you"]
        if state == "held":
            title = f"{ask['app']} wrote a question for {who}"
        elif state == "drafted":
            title = f"{ask['drafted_by']} wrote an answer for {who}"
        elif theirs:
            title = f"{who} asked you a question"
        elif state in ("answered", "declined"):
            title = f"{who} {state} your question"
        else:
            title = f"You asked {who} a question"
        # Words another person sent: the question to the one asked, the answer to the asker.
        answered = not theirs and bool(ask["answer"])
        out.append(
            InboxItem(
                # The keys the notifications name (asks.py `_tell`).
                key=("askme:" if state in ("held", "drafted") else "ask:") + ask["id"],
                kind="ask",
                title=title,
                kind_label="Ask",
                at=ask["at"],
                href=f"/asks/{ask['id']}",
                href_label="Review" if ask["waits"] else "Open",
                waiting=ask["waits"],
                fresh=not theirs and state in ("answered", "declined"),
                version=state,
                status=status,
                status_class=css,
                quote=_clip(ask["answer"] if answered else ask["question"], QUOTE_CHARS),
                quote_label=f"In {who}’s words" if theirs or answered else "Question",
            )
        )
    return out


def org_items(
    invites: Iterable[Mapping[str, Any]], notes: Iterable[Mapping[str, Any]]
) -> list[InboxItem]:
    """Organizations (orgs.py): invites to answer, and what changed for this person."""
    out = [
        InboxItem(
            key=f"org:{i['id']}",
            kind="org",
            title=f"{i['by']} invited you to {i['org']}",
            kind_label="Organization",
            at=_moment(i["sent"]),
            href=f"/orgs/invite/{i['id']}",
            href_label="Read the invite",
            waiting=True,
            version="open",
            status="Waiting for you",
            status_class="pending",
            summary="The invite says who would see what. Nothing is visible unless you join.",
        )
        for i in invites
    ]
    for n in notes:
        who, org = ", ".join(n.get("who") or []), n["name"]
        title = {
            "viewers": f"{who} can now see your activity in {org}",
            "joined": f"{who} joined {org}",
            "removed": f"You were removed from {org}",
            "on_top": f"You are now at the top of {org}",
            "names_on": f"{org} now shows file names and email subjects",
            "names_off": f"{org} now hides file names and email subjects",
            "deleted": f"{org} was deleted",
        }.get(n["what"])
        if title is None:
            continue
        over = n["what"] == "deleted"
        page = "" if n["what"] in ("joined", "on_top") else "/you"
        out.append(
            InboxItem(
                key=f"org:{n['id']}",
                kind="org",
                title=title,
                kind_label="Organization",
                at=_moment(n["at"]),
                href="/orgs" if over else f"/orgs/{n['org']}{page}",
                href_label="Open",
                fresh=True,
                version="1",
            )
        )
    return out


def limit_items(limits: Mapping[str, Any], names: Mapping[str, str]) -> list[InboxItem]:
    """Limits this person set that ran out and wait for an answer. `limits` by subject
    name, `names` what to call each one: one with no name is gone."""
    from .limits import more_text, ran_out, text

    out: list[InboxItem] = []
    for subject, limit in limits.items():
        who = names.get(subject)
        if limit is None or not limit.waiting or not who:
            continue
        at = datetime.fromtimestamp(limit.out_at, UTC).isoformat()
        out.append(
            InboxItem(
                # The key the notification names (limits.py `on_asked`).
                key=f"limit:{limit.period}",
                kind="limit",
                title=f"{who} used up {ran_out(limit)}",
                kind_label="Limit",
                at=at,
                href="/connections#limits",
                href_label="Change the limit",
                waiting=True,
                version=limit.period,
                status="Waiting for you",
                status_class="pending",
                facts=[("Limit", text(limit)), ("Reached", when(at))],
                limit={"subject": subject, "period": limit.period, "more": more_text(limit)},
            )
        )
    return out


def _moment(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).isoformat()


def handoff_items(rows: Iterable[Mapping[str, Any]]) -> list[InboxItem]:
    """Handoffs, as the Handoffs page lists them (pages/handoffs.py `row`). What the other
    side wrote is read on the handoff's own page."""
    out: list[InboxItem] = []
    for row in rows:
        waits = bool(row["waits"])
        if row["over"] and len(out) >= HISTORY:
            continue
        name = f"“{_clip(row['title'], 100)}”"
        who = row["other"]
        if row["state"] == "draft":
            title = f"{name} for {who} is not sent yet"
        elif row["yours"] == "sent":
            title = f"{name} for {who}"
        else:
            title = f"{name} from {who}"
        out.append(
            InboxItem(
                # The key the notifications name (handoffs/service.py `_tell_person`).
                key=f"handoff:{row['id']}",
                kind="handoff",
                title=title,
                kind_label="Handoff",
                at=row["history"][-1]["at"],
                href=f"/handoffs/{row['id']}",
                href_label="Review" if waits else "Open",
                waiting=waits,
                version=row["words"],
                status=row["words"],
                status_class=row["css"],
                handoff={"id": row["id"], "more": row["more"]} if row.get("more") else None,
            )
        )
    return out


# What an assistant did to its own wake-up (bridge/webhooks.py), as title and status.
_WAKE_DID = {
    "set": ("set a wake-up", "Set"),
    "cleared": ("removed its wake-up", "Removed"),
    "paused": ("paused its wake-up", "Paused"),
    "on": ("turned its wake-up on again", "On"),
}


def wake_items(
    asks: Iterable[Mapping[str, Any]], notes: Iterable[Mapping[str, Any]]
) -> list[InboxItem]:
    """Wake-up changes: those that wait for this person, and those an assistant made
    itself. Only the host is named: the rest of the address can be a secret."""
    out: list[InboxItem] = []
    for a in asks:
        out.append(
            InboxItem(
                key=f"wake-ask:{a['id']}",
                kind="wake",
                title=f"{a['label']} wants a new wake-up address: {a['host']}",
                kind_label="Wake-up · waiting for your approval",
                at=str(a.get("at") or ""),
                href="/activity?tab=mailbox#wake-asks",
                href_label="Approve or deny",
                waiting=True,
                version="pending",
                status="Waiting for you",
                status_class="pending",
                summary="A wake-up address is pinged when mail arrives for an assistant. "
                "Nothing changes until you approve.",
                facts=[
                    ("Assistant", a["label"]),
                    ("New address", a["host"]),
                    ("Now", a.get("now_host") or "No wake-up"),
                    ("Asked", when(a.get("at"))),
                ],
            )
        )
    for n in notes:
        did, status = _WAKE_DID.get(str(n.get("what")), ("changed its wake-up", "Changed"))
        who = str(n.get("label") or "An API token")
        out.append(
            InboxItem(
                key=f"wake:{n.get('app')}",
                kind="wake",
                title=f"{who} {did}: {n.get('host')}",
                kind_label="Wake-up · changed by an assistant",
                at=str(n.get("at") or ""),
                href="/connections#assistants",
                href_label="Open in Connections",
                fresh=True,
                version=f"{n.get('what')} {n.get('at')}",
                status=status,
                summary="The assistant did this itself. This address is pinged when mail "
                "arrives for it. If you did not expect it, remove the wake-up in Connections.",
                facts=[
                    ("Assistant", who),
                    ("Address", str(n.get("host") or "")),
                    ("When", when(n.get("at"))),
                ],
            )
        )
    return out


def event_items(
    asks: Iterable[Mapping[str, Any]], notes: Iterable[Mapping[str, Any]]
) -> list[InboxItem]:
    """The hosts assistants want events sent to: those that wait for this person, and each
    assistant's first one, which this server knows and allowed by itself."""
    out = [
        InboxItem(
            key=f"event-ask:{a['id']}",
            kind="wake",
            title=f"{a['label']} wants events sent to {a['host']}",
            kind_label="Events · waiting for your approval",
            at=str(a.get("at") or ""),
            href="/activity?tab=mailbox#wake-asks",
            href_label="Approve or deny",
            waiting=True,
            version="pending",
            status="Waiting for you",
            status_class="pending",
            summary="An event says that something happened, such as an approval. It carries an "
            "id and a time, never names or text. Nothing is sent until you approve.",
            facts=[
                ("Assistant", str(a["label"])),
                ("Host", str(a["host"])),
                ("Asked", when(a.get("at"))),
            ],
        )
        for a in asks
    ]
    out += [
        InboxItem(
            key=f"event-host:{n['grant']}",
            kind="wake",
            title=f"{n['label']} gets events at {n['host']}",
            kind_label="Events · set by an assistant",
            at=str(n.get("at") or ""),
            href="/connections#assistants",
            href_label="Open in Connections",
            fresh=True,
            version=str(n.get("at")),
            status="On",
            summary="The assistant did this itself, at an address this server knows. If you did "
            "not expect it, end it in Connections.",
            facts=[
                ("Assistant", str(n["label"])),
                ("Host", str(n["host"])),
                ("When", when(n.get("at"))),
            ],
        )
        for n in notes
    ]
    return out


def pairing_items(links: Iterable[Mapping[str, Any]]) -> list[InboxItem]:
    """Pairings waiting for this person's approval (bridge list_links rows)."""
    from .rendering import started_text  # rendering imports the page helpers

    out: list[InboxItem] = []
    for link in links:
        if link.get("status") != "pending_approval" or link.get("you_approved"):
            continue
        peer = str(link.get("peer_email") or "")
        own = not peer or peer == link.get("you")
        out.append(
            InboxItem(
                key=f"pairing:{link['link_id']}",
                kind="pairing",
                title="Pair two of your assistants" if own else f"Pair with {peer}",
                kind_label="Pairing · waiting for your approval",
                at=str(link.get("created_at") or ""),
                href=str(link.get("manage_url") or "/sharing?tab=people"),
                href_label="Approve or deny",
                waiting=True,
                version="pending",
                status="Waiting for you",
                status_class="pending",
                summary=(
                    "Once you approve, these two assistants can send each other messages."
                    if own
                    else "Once you both approve, you can share files with each other."
                ),
                facts=[
                    *([] if own else [("Person", peer)]),
                    ("Invite", started_text(link.get("made_by") or link.get("started_by")))
                    if own or link.get("created_by_you")
                    else ("Invite", "Theirs"),
                    *(
                        [("Your side", started_text(link.get("started_by")))]
                        if own or not link.get("created_by_you")
                        else []
                    ),
                    ("Started", when(link.get("created_at"))),
                ],
            )
        )
    return out


def mail_items(conversations: Iterable[Mapping[str, Any]]) -> list[InboxItem]:
    """Conversations between this person's own assistants (pages.settings
    group_conversations). Messages inside one read oldest first."""
    out: list[InboxItem] = []
    for c in conversations:
        messages = list(c.get("messages") or [])
        if not messages:
            continue
        latest = messages[-1]
        people = list(c.get("people") or [])
        count = len(messages)
        out.append(
            InboxItem(
                key=f"mail:{c['id']}",
                kind="mail",
                title=f"{count} message{'' if count == 1 else 's'} between "
                + " and ".join(str(p) for p in people),
                kind_label="Mailbox · your own assistants",
                at=str(c.get("last_at") or ""),
                href=f"/activity?tab=mailbox#convo-{c['id']}",
                href_label="Open in Mailbox",
                fresh=True,
                version=str(c.get("last_at") or ""),
                summary="Your assistants passed notes through the mailbox. Reading them here "
                "doesn’t mark them read for your assistants.",
                facts=[
                    ("Between", " and ".join(str(p) for p in people)),
                    ("Latest", when(c.get("last_at"))),
                ],
                quote=_clip(latest.get("body"), QUOTE_CHARS),
                quote_label=f"Latest message, from {latest.get('from')} (plain text)",
            )
        )
    return out


def drop_items(drops: Iterable[Mapping[str, Any]], size: Any) -> list[InboxItem]:
    """Files paired people sent this person (drops.DropBox.received rows). `size` turns a
    byte count into words."""
    out: list[InboxItem] = []
    for d in drops:
        saved = bool(d.get("saved_file_id"))
        sender = str(d.get("from") or "Someone")
        facts: list[tuple[str, Any]] = [("From", sender), ("File", str(d.get("name") or ""))]
        if d.get("size"):
            facts.append(("Size", size(d.get("size"))))
        facts.append(
            ("Saved", "To your Google Drive") if saved else ("Deleted", when(d.get("expires_at")))
        )
        out.append(
            InboxItem(
                key=f"drop:{d['id']}",
                kind="drop",
                title=f"{sender} sent you “{d.get('name') or 'a file'}”",
                kind_label="File from a paired person",
                at=str(d.get("at") or ""),
                href="/sharing?tab=with-me#sent-to-you",
                href_label="Open" if saved else "Download or save",
                fresh=not saved,
                version=str(d.get("at") or ""),
                status="Saved" if saved else "",
                status_class="ok" if saved else "",
                summary=(
                    "You saved this file to your Google Drive."
                    if saved
                    else "Bot RBAC keeps it until it is deleted, unless you save it to your Drive. "
                    "Your assistants can’t see it unless you let them."
                ),
                facts=facts,
            )
        )
    return out


_REQUEST_SAYS = {
    "open": ("Not started", "{of} has not taken it up."),
    "working": ("Being worked on", "{of} said it was working on it."),
    "needs_input": ("Waiting for an answer", "{of} asked {by} a question."),
}


def _quiet_for(seconds: float) -> str:
    days = int(seconds // 86400)
    if days >= 1:
        return f"{days} day{'' if days == 1 else 's'}"
    hours = max(int(seconds // 3600), 1)
    return f"{hours} hour{'' if hours == 1 else 's'}"


def _quiet(updated_at: Any, now: float, after: int) -> tuple[float, str, str] | None:
    """How long something has not moved, when it became a nudge, and the version that makes
    it unread again every QUIET_AFTER. None while it is not quiet yet."""
    moved = parse_ts(str(updated_at or ""))
    if moved is None:
        return None
    idle = now - moved.timestamp()
    if idle < after:
        return None
    since = datetime.fromtimestamp(moved.timestamp() + after, UTC).isoformat()
    return idle, since, f"{updated_at}|{int(idle // QUIET_AFTER)}"


def nudge_items(
    tasks: Iterable[Mapping[str, Any]], plans: Iterable[Mapping[str, Any]], now: float
) -> list[InboxItem]:
    """Work between this person's own assistants that stopped moving: a request nobody
    finished, a plan that is quiet or stuck. Nothing waits for a decision here; the item
    says so the person can look. Subjects and titles are an assistant's words, kept in
    the quote."""
    out: list[InboxItem] = []
    for task in tasks:
        says = _REQUEST_SAYS.get(str(task.get("state")))
        quiet = _quiet(task.get("updated_at"), now, QUIET_AFTER)
        if says is None or quiet is None:
            continue
        idle, since, version = quiet
        by, of = str(task.get("asked_by")), str(task.get("asked_of"))
        out.append(
            InboxItem(
                key=f"nudge:{task['link_id']}:{task['thread_id']}",
                kind="nudge",
                title=f"Quiet for {_quiet_for(idle)}: what {by} asked {of}",
                kind_label="Mailbox · quiet request",
                at=since,
                href=f"/activity?tab=mailbox#convo-{task['link_id']}-{task['thread_id']}",
                href_label="Open in Mailbox",
                fresh=True,
                version=version,
                status=says[0],
                summary=says[1].format(by=by, of=of) + " Nothing has happened since.",
                facts=[
                    ("Asked by", by),
                    ("Asked of", of),
                    ("Last moved", when(task.get("updated_at"))),
                ],
                quote=_clip(task.get("subject"), QUOTE_CHARS),
                quote_label=f"Subject, from {by} (plain text)",
            )
        )
    for plan in plans:
        if plan.get("state") != "active":
            continue
        stuck = bool(plan.get("stuck"))
        quiet = _quiet(plan.get("updated_at"), now, STUCK_AFTER if stuck else QUIET_AFTER)
        if quiet is None:
            continue
        idle, since, version = quiet
        out.append(
            InboxItem(
                key=f"nudge-plan:{plan['link_id']}:{plan['plan_id']}",
                kind="nudge",
                title=("A plan is stuck" if stuck else f"Quiet for {_quiet_for(idle)}: a plan"),
                kind_label="Mailbox · stuck plan" if stuck else "Mailbox · quiet plan",
                at=since,
                href=f"/activity?tab=mailbox#link-{plan['link_id']}",
                href_label="Open in Mailbox",
                fresh=True,
                version=version,
                status="Stuck" if stuck else "Quiet",
                status_class="bad" if stuck else "",
                summary=(
                    "A step is blocked or failed, and no other step can start. "
                    "You can cancel the plan in Mailbox, or tell an assistant what to do."
                    if stuck
                    else "No step has moved since then."
                ),
                facts=[
                    ("Started by", str(plan.get("created_by"))),
                    ("Steps finished", str(plan.get("progress"))),
                    ("Last moved", when(plan.get("updated_at"))),
                ],
                quote=_clip(plan.get("title"), QUOTE_CHARS),
                quote_label=f"Title, from {plan.get('created_by')} (plain text)",
            )
        )
    return out


def offline_items(
    wakes: Iterable[Mapping[str, Any]],
    subscriptions: Iterable[Mapping[str, Any]],
    names: Mapping[str, str],
) -> list[InboxItem]:
    """An assistant that can no longer be reached: its wake-up failed the last time mail
    came for it, or the events it asked for stopped after every retry failed. Only the
    host is named. `names`: what the person calls each connection, by its id."""
    out: list[InboxItem] = []
    for w in wakes:
        who = names.get(str(w["app"]), "An assistant")
        http = f", HTTP {w['http']}" if w.get("http") else ""
        out.append(
            InboxItem(
                key=f"wake-failed:{w['app']}",
                kind="wake",
                title=f"{who} could not be woken",
                kind_label="Wake-up · failed",
                at=str(w.get("since") or ""),
                href=f"/connections#app-{w['app']}",
                href_label="Open in Connections",
                fresh=True,
                version=str(w.get("since") or ""),
                status="Failed",
                status_class="bad",
                summary="Mail for it is kept, and it reads it the next time it checks. "
                "Once its address works again, use Send test wake in Connections.",
                facts=[
                    ("Assistant", who),
                    ("Address", str(w.get("host") or "")),
                    ("Failing since", when(w.get("since"))),
                    ("Last try", f"{when(w.get('at'))}: {w.get('error')}{http}"),
                ],
            )
        )
    for sub in subscriptions:
        if not sub.get("suspended"):
            continue
        who = names.get(str(sub["grant"]), "An assistant")
        out.append(
            InboxItem(
                key=f"events-stopped:{sub['id']}",
                kind="wake",
                title=f"Events for {who} stopped",
                kind_label="Events · not getting through",
                at=str(sub.get("failing_since") or ""),
                href=f"/connections#app-{sub['grant']}",
                href_label="Open in Connections",
                fresh=True,
                version=str(sub.get("failing_since") or ""),
                status="Stopped",
                status_class="bad",
                summary="Every try failed, so nothing more is sent there. "
                "It starts again when the assistant asks for these events again.",
                facts=[
                    ("Assistant", who),
                    ("Event", str(sub.get("title") or "")),
                    ("Host", str(sub.get("host") or "")),
                    ("Failing since", when(sub.get("failing_since"))),
                    ("Last error", str(sub.get("last_error") or "")),
                ],
            )
        )
    return out


def gather(*groups: Iterable[InboxItem]) -> list[InboxItem]:
    items = [item for group in groups for item in group]
    items.sort(key=_sort_key, reverse=True)
    return items


# ---- read and unread ----------------------------------------------------------------


class ReadMarks:
    """Which items this person has read, on their own store. One small JSON record.

    Each change reads the record, changes it and writes it back, which is not one atomic
    step: two tabs marking items at the same moment can lose one mark. The worst that does
    is show an item as unread again, so no lock is taken.
    """

    def __init__(self, store: Any):
        self.store = store

    def load(self) -> dict[str, str]:
        raw = self.store.get(READ_KEY)
        try:
            data = json.loads(raw) if raw else {}
        except ValueError:
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(k): str(v) for k, v in data.items() if isinstance(v, str)}

    def _save(self, marks: dict[str, str], items: list[InboxItem]) -> None:
        # Only marks for items listed now are kept. The Inbox lists a bounded window (the
        # newest HISTORY decided requests per kind, the newest drops), so an item that drops
        # out of it and later comes back reads as unread. If the window ever changes shape,
        # for example a list cut short by many pending requests, this is where it shows.
        live = {item.key for item in items}
        kept = {k: v for k, v in marks.items() if k in live}
        if len(kept) > READ_MAX:
            kept = dict(list(kept.items())[-READ_MAX:])
        self.store.set(READ_KEY, json.dumps(kept, separators=(",", ":")), ex=READ_TTL)

    @staticmethod
    def apply(items: list[InboxItem], marks: Mapping[str, str]) -> None:
        for item in items:
            mark = marks.get(item.key)
            item.unread = (
                item.waiting or mark == FORCED_UNREAD or (item.fresh and mark != item.version)
            )

    @staticmethod
    def _read(marks: dict[str, str], item: InboxItem) -> None:
        if item.fresh:
            marks[item.key] = item.version
        else:
            marks.pop(item.key, None)

    def mark_read(
        self, items: list[InboxItem], key: str, marks: dict[str, str] | None = None
    ) -> None:
        """`marks`: the record the caller already loaded, to save reading it again."""
        marks = self.load() if marks is None else dict(marks)
        for item in items:
            if item.key == key:
                self._read(marks, item)
        self._save(marks, items)
        self.apply(items, marks)

    def mark_unread(self, items: list[InboxItem], key: str) -> None:
        marks = self.load()
        # An item that waits for a decision is unread anyway. A mark on it would outlive the
        # decision and keep the decided item unread, so none is kept.
        if any(item.key == key and not item.waiting for item in items):
            marks[key] = FORCED_UNREAD
        self._save(marks, items)
        self.apply(items, marks)

    def mark_all_read(self, items: list[InboxItem]) -> int:
        """Everything read except what waits for a decision. Returns how many still wait."""
        marks = self.load()
        for item in items:
            self._read(marks, item)
        self._save(marks, items)
        self.apply(items, marks)
        return sum(1 for item in items if item.waiting)
