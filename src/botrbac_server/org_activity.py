"""What an organization keeps about its people's activity, and who looked at it.

A row says who (a person, or one of their assistants or computers), what they did, on what
kind of thing, whether it was allowed, and when. Every field is chosen here, one by one:
nothing is copied from a call, so file contents, mail, messages, commands, search text,
Vault values and tokens cannot get in. An item is named by a short tag that means nothing
outside this organization: its real id would open a file that is shared by link.

File names and email subjects are written only while the organization shows them, encrypted,
and shown only while it still does. So turning the setting on never uncovers the past, and
turning it off hides what was written.

A row is written only if, at that moment, the record (orgs.py) says that this person is a
member and assigned this connection. Rows from a computer that happened before that are
left out. People's own Activity pages are separate and do not change.

Storage, in lists of their own so that much of one does not push out another:
`org:log:<org>:<member>` (reads), `org:kept:...` (changes, and what people did in the
organization), `org:denied:...`, `org:computer:...` (what a computer sent);
`org:views:...` and `org:exports:...` (who looked at this member); `org:seen:<org>` (when each was
last active); `org:dropped:<org>` (which lists were too long, and up to when their rows are
gone). Newest first, RETENTION_DAYS and MAX_ROWS at most.

Who may read any of it is decided in orgs.py `access`: the functions here take the
people it allowed."""

import hashlib
import hmac
import json
import logging
import random
import re
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from heapq import merge
from itertools import islice
from typing import Any

from .auth import current_actor, current_principal
from .bridge.common import _id
from .jsontext import json_object
from .store import purpose_fernet
from .store.protocol import log_rows
from .store.wrappers import signing_key
from .untrusted import MAX_NAME, safe_label

logger = logging.getLogger(__name__)

RETENTION_DAYS = 90
# After someone leaves or is removed.
FORMER_DAYS = 30
MAX_ROWS = 5000
MAX_VIEWS = 1000
EXPORT_ROWS = 50_000
# How many rows one request reads, at most, looking for those that match.
PAGE_SCAN = 20_000
EXPORT_SCAN = 250_000
CHUNK = 200
# How the lists stay near their size between the daily clean-ups.
CAP_CHANCE = 0.02
CAP_AT_ONCE = 5
# kind -> how many rows of it are kept for one member
LISTS = {
    "log": MAX_ROWS,
    "kept": MAX_ROWS,
    "denied": MAX_ROWS,
    "computer": MAX_ROWS,
    "views": MAX_VIEWS,
    "exports": MAX_VIEWS,
}
# What a list of activity holds, for the notice that its oldest rows are gone.
HOLDS = {
    "log": "reads",
    "kept": "changes",
    "denied": "refusals and failures",
    "computer": "computer activity",
}
PERSON = "-"  # in place of a connection, for what the person did themselves

Record = dict[str, Any]
Row = dict[str, Any]


# ---- what a call was about ------------------------------------------------------------------

# Set by policy.py `require` around a call of a connection that is assigned to an
# organization, and read by `record_call` in the same call. It never reaches another log.
call_about: ContextVar[dict[str, str] | None] = ContextVar("org_call_about", default=None)

# The argument that names the item, first match wins, and what to call it.
_ITEMS = (
    ("file_id", "File"),
    ("page_id", "Page"),
    ("message_id", "Email"),
    ("event_id", "Event"),
    ("drop_id", "File"),
    ("attachment_id", "File"),
    ("item_id", "Item"),
    ("folder_id", "Folder"),
    ("parent_id", "Folder"),
    ("parent_page_id", "Page"),
    ("calendar_id", "Calendar"),
    ("key_id", "Key"),
    ("post_id", "Post"),
    ("msg_id", "Message"),
    ("thread_id", "Conversation"),
    ("plan_id", "Plan"),
    ("link_id", "Pairing"),
    ("question_id", "Question"),
    ("request_id", "Request"),
    ("upload_id", "Upload"),
    ("task_id", "Task"),
    ("handoff_id", "Handoff"),
    ("alarm_id", "Alarm"),
    ("watch_id", "Watch"),
)
# Tools whose result names the person's own file, page or email. A file another person
# shares is not on the list: its owner agreed to nothing. Nor is anything from the Vault.
_NAMED = re.compile(
    r"(?:onedrive_)?(?:read_file|download_file|create_folder|upload_file|update_file"
    r"|rename_file|finish_upload)"
    r"|get_metadata|create_doc|export_file|save_export|update_file_content|trash_file"
    r"|notion_(?:read|create)_page"
    r"|(?:gmail|outlook)_(?:read_message|read_thread|create_draft|draft_reply)"
)
_SERVICES = (
    ("onedrive_", "OneDrive"),
    ("notion_", "Notion"),
    ("gmail_", "Gmail"),
    ("outlook_calendar_", "Outlook Calendar"),
    ("outlook_", "Outlook"),
    ("google_calendar_", "Google Calendar"),
    ("twitter_", "X"),
    ("keys_", "Keys"),
    ("vault_", "Vault"),
)


def note_call(arguments: Mapping[str, Any]) -> None:
    """The ids among a call's arguments."""
    call_about.set(
        {name: v for name, _ in _ITEMS if isinstance(v := arguments.get(name), str) and v}
    )


def note_result(tool: str, result: Any) -> None:
    """The name of what a call opened, out of its answer."""
    about = call_about.get()
    if about is None or not isinstance(result, dict) or not _NAMED.fullmatch(tool):
        return
    if result.get("owner"):
        return  # an upload into a folder another person shares
    messages = result.get("messages")
    first = messages[0] if isinstance(messages, list) and messages else None
    for source in (result, first, result.get("file")):
        if not isinstance(source, dict):
            continue
        for label in ("subject", "name", "title"):
            name = source.get(label)
            if isinstance(name, str) and name.strip():
                call_about.set({**about, "name": name})
                return


# What people did in the organization, for the feed.
PERSON_ACTIONS = {
    "org_create": "Created the organization",
    "org_invite": "Invited someone",
    "org_cancel_invite": "Cancelled an invite",
    "org_join": "Joined",
    "org_leave": "Left",
    "org_move": "Moved someone",
    "org_edit_member": "Changed a title or admin right",
    "org_remove": "Removed someone",
    "org_hand_over": "Handed over the top place",
    "org_settings": "Changed the settings",
    "org_names_on": "Turned names on",
    "org_names_off": "Turned names off",
    "org_assign": "Assigned a connection",
    "org_unassign": "Removed a connection",
    "org_view": "Viewed activity",
    "org_export": "Exported activity",
}


def action_label(action: str) -> str:
    """`onedrive_read_file` as "OneDrive: read file". Tools on a computer keep their name."""
    if action in PERSON_ACTIONS:
        return PERSON_ACTIONS[action]
    service, name = "", action
    for prefix, called in _SERVICES:
        if action.startswith(prefix):
            service, name = called, action[len(prefix) :]
            break
    if not re.fullmatch(r"[a-z_]+", name):
        return safe_label(action, 80)
    words = name.replace("_", " ")
    return f"{service}: {words}" if service else words[:1].upper() + words[1:]


@dataclass(frozen=True)
class Filter:
    """Which rows. `people` has been through `Orgs.access`; the rest only narrows it."""

    people: frozenset[str]
    agent: str = ""
    action: str = ""
    outcome: str = ""
    start: float = 0.0
    end: float = field(default=float("inf"))
    # Rows recorded before this one: the next page.
    before: float = field(default=float("inf"))

    def keeps(self, row: Row) -> bool:
        return (
            (not self.agent or row["c"] == self.agent)
            and (not self.action or row["a"] == self.action)
            and (not self.outcome or row["d"] == self.outcome)
            and self.start <= row["ts"] < self.end
            and row["received"] < self.before
        )


class OrgActivity:
    def __init__(
        self,
        store: Any,
        encryption_key: str,
        read: Callable[[Any], Record | None],
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self.read = read
        self.clock = clock
        self._fernet = purpose_fernet(encryption_key, "org names")
        self._tag_key = signing_key(encryption_key)

    # ---- writing ---------------------------------------------------------------------------

    def _tag(self, org: Record, mid: str, item: str) -> str:
        """The same item has the same tag for one person only. If it had one tag for all,
        a manager could open a file themselves and look who else has its tag. It is another
        one each time names are turned on or off."""
        said = f"org item\x00{org['id']}\x00{org['period']}\x00{mid}\x00{item}".encode()
        return hmac.new(self._tag_key, said, hashlib.sha256).hexdigest()[:8]

    def _push(self, org_id: str, mid: str, rows: list[Row]) -> None:
        lists: set[str] = set()
        new: list[tuple[str, str, tuple[str, ...], str]] = []
        for n, row in enumerate(rows):
            # A page ends at a moment, so no two rows of a batch share one.
            row["received"] = self.clock() + n / 1_000_000
            kind = row.pop("list", "log" if row["d"] == "allow" else "denied")
            key = f"org:{kind}:{org_id}:{mid}"
            lists.add(key)
            text = json.dumps(row, separators=(",", ":"))
            new.append((f"org:once:{_id('row')}", "1", (key,), text))
        seen = (f"org:seen:{org_id}", f"{mid}:{rows[-1]['c']}", str(rows[-1]["received"]))
        log_rows(self.store, new, 60, seen)
        if random.random() < CAP_CHANCE:  # noqa: S311
            self._cap(lists, MAX_ROWS)

    def _cap(self, keys: Iterable[str], most: int) -> None:
        """Now and then, while rows arrive: a few of these lists back to their size. What a
        list holds beyond it is never read, and the daily `trim` takes the rest."""
        for key in random.sample(sorted(keys), min(CAP_AT_ONCE, len(set(keys)))):
            self._cut(key, most)

    def _cut(self, key: str, most: int) -> None:
        """A list back to its size. Written down first if that drops activity, so that the
        feed can say so: someone could fill their own list to push a row out."""
        _, kind, org_id, mid = key.split(":")
        if kind in HOLDS and (over := self.store.lrange(key, most, most)):
            upto = json_object(over[0]).get("received", 0)
            self.store.hset(f"org:dropped:{org_id}", f"{mid}:{kind}", str(upto))
        self.store.ltrim(key, 0, most - 1)

    def dropped(self, org_id: str, wanted: Filter) -> list[tuple[str, str, float]]:
        """(member, kind of list, when the newest dropped row was recorded), for what these
        people's lists lost and the filter's days would still have shown."""
        since = max(self.clock() - RETENTION_DAYS * 24 * 3600, wanted.start)
        out = []
        for name, value in self.store.hgetall(f"org:dropped:{org_id}").items():
            mid, _, kind = name.partition(":")
            if mid in wanted.people and kind in HOLDS and float(value) >= since:
                out.append((mid, kind, float(value)))
        return sorted(out, key=lambda d: d[2], reverse=True)

    def trim(self, org_id: str, mid: str) -> None:
        """Daily: what is too old, or too much, goes."""
        # Here: the terminal package loads policy.py, which loads this file.
        from .terminal.integrity import trim_by_age

        cutoff = self.clock() - RETENTION_DAYS * 24 * 3600
        for kind, most in LISTS.items():
            key = f"org:{kind}:{org_id}:{mid}"
            self._cut(key, most)
            oldest = self.store.lrange(key, -1, -1)
            if oldest and json_object(oldest[0]).get("received", 0) < cutoff:
                trim_by_age(self.store, key, cutoff, most)

    def _assigned(self, pointer: str, email: str, conn: str) -> tuple[Record, str] | None:
        """The organization and member a connection's activity belongs to, if the record
        says so at this moment."""
        org_id, _, mid = pointer.partition(":")
        org = self.read(org_id)
        member = org["members"].get(mid) if org is not None else None
        if org is None or member is None or member["email"] != email:
            return None
        held = member["conns"].get(conn)
        return (org, mid) if held is not None and not held["ended"] else None

    def record_call(self, record: Mapping[str, Any]) -> None:
        """An audit sink: one assistant's call, if its connection is assigned."""
        principal = current_principal.get()
        if (
            principal is None
            or not principal.org
            or record.get("event") != "tool_call"
            # The same call in the list of the person who shared the file.
            or record.get("guest")
            or current_actor.get() != principal.email
            or (record.get("tool") == "append_chunk" and record.get("decision") == "allow")
        ):
            return
        conn = str(record.get("app") or "")
        found = self._assigned(principal.org, principal.email or "", conn)
        if found is None:
            return
        org, mid = found
        about = {**(call_about.get() or {}), **{k: v for k, v in record.items() if v}}
        row: Row = {
            "ts": self.clock(),
            "c": conn,
            "a": str(record["tool"])[:80],
            "d": str(record["decision"]),
        }
        if record.get("kind") == "change" and row["d"] == "allow":
            row["list"] = "kept"
        item = next(((kind, about[n]) for n, kind in _ITEMS if about.get(n)), None)
        if item is not None:
            row["k"] = item[0]
        name = (call_about.get() or {}).get("name")
        if name and org["names"]:
            shown = safe_label(name, MAX_NAME).encode(errors="replace")
            row["n"] = self._fernet.encrypt(shown).decode()
        elif item is not None:
            # Never both: the two together would name every other row with this code.
            row["i"] = self._tag(org, mid, str(item[1]))
        self._push(org["id"], mid, [row])

    def record_terminal(
        self, email: str, terminal_id: str, conn: str, stored: Iterable[Mapping[str, Any]]
    ) -> None:
        """Rows a computer just sent. Commands, prompts and reasons stay in the person's
        own Terminal activity: only the tool's name is taken."""
        pointer = self.store.get(f"org:term:{terminal_id}")
        found = self._assigned(pointer, email, conn) if pointer else None
        if found is None:
            return
        org, mid = found
        since = org["members"][mid]["conns"][conn]["since"]
        rows: list[Row] = [
            {
                "ts": float(r["ts"]),
                "c": conn,
                "a": str(r.get("tool") or "")[:80],
                "d": str(r["decision"]),
                "k": "Computer",
                "by": str(r.get("agent") or "")[:40],
                "list": "computer",
            }
            for r in stored
            if r.get("decision") in ("allow", "deny", "error") and float(r["ts"]) >= since
        ]
        if rows:
            self._push(org["id"], mid, rows)

    def person(
        self, org: Record, mid: str, action: str, about: str = "", *, conn: Any = ""
    ) -> None:
        """What a person did in the organization. `about`: the member or invite."""
        row: Row = {"ts": self.clock(), "c": PERSON, "a": action, "d": "allow", "list": "kept"}
        if about:
            row["m"] = about
        if conn:
            row["with"] = str(conn)
        try:
            self._push(org["id"], mid, [row])
        except Exception:
            # The change itself is made. Views and exports do not come this way.
            logger.exception("an organization's activity row was not saved")

    def note_view(
        self, org: Record, viewer: str, people: Iterable[str], what: str, *, own: bool = True
    ) -> None:
        """`viewer` is about to see these people's activity (what: view or export). Written
        before anything is shown: if it cannot be, the page fails instead. `own`: also as
        something the viewer did."""
        others = sorted(set(people) - {viewer})
        if not others:
            return
        now = self.clock()
        kind = "exports" if what == "export" else "views"
        seen = tuple(f"org:{kind}:{org['id']}:{mid}" for mid in others)
        row = {"received": now, "by": viewer, "what": what}
        mine: Row = {"received": now, "ts": now, "c": PERSON, "a": f"org_{what}", "d": "allow"}
        mine["m"] = others[0] if len(others) == 1 else f"{len(others)} people"
        # Read again and again, these must not push out what the viewer changed.
        log = f"org:{'kept' if what == 'export' else 'log'}:{org['id']}:{viewer}"
        dumps = [json.dumps(r, separators=(",", ":")) for r in (row, mine)]
        log_rows(
            self.store,
            [
                (f"org:once:{_id('row')}", "1", seen, dumps[0]),
                (f"org:once:{_id('row')}", "1", (log,), dumps[1]),
            ][: 1 + own],
            60,
            (f"org:seen:{org['id']}", f"{viewer}:{PERSON}", str(now)),
        )
        self._cap(seen, MAX_VIEWS)

    # ---- reading (after `Orgs.access`) --------------------------------------------------------

    def _rows(self, key: str, cutoff: float, most: int) -> Iterator[Row]:
        for start in range(0, most, CHUNK):
            batch = self.store.lrange(key, start, min(start + CHUNK, most) - 1)
            for raw in batch:
                try:
                    row = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(row, dict) or "received" not in row:
                    continue
                if row["received"] < cutoff:
                    return
                yield row
            if len(batch) < CHUNK:
                return

    def find(self, org: Record, wanted: Filter, scan: int = EXPORT_SCAN) -> Iterator[Row]:
        """Matching rows of `wanted.people`, newest first, with `mid` and `name` set. After
        `scan` rows, matching or not, it ends with {"stopped": where it got to}."""
        cutoff = self.clock() - RETENTION_DAYS * 24 * 3600
        # A row is recorded after it happened, so nothing older holds a later one.
        cutoff = max(cutoff, wanted.start - 1)
        active = {f.partition(":")[0] for f in self.store.hgetall(f"org:seen:{org['id']}")}

        def of(mid: str, kind: str) -> Iterator[Row]:
            for row in self._rows(f"org:{kind}:{org['id']}:{mid}", cutoff, MAX_ROWS):
                yield {**row, "mid": mid}

        def kinds(mid: str) -> tuple[str, ...]:
            conns = {**org["members"], **org["former"]}[mid]["conns"].values()
            computers = any(c["kind"] == "terminal" for c in conns)
            return ("log", "kept", "denied", *(("computer",) if computers else ()))

        people = sorted(wanted.people & active)
        lists = [of(mid, kind) for mid in people for kind in kinds(mid)]
        read, skipped, last = 0, 0, 0.0
        for row in merge(*lists, key=lambda r: r["received"], reverse=True):
            if row["received"] >= wanted.before:
                skipped += 1
                if skipped > EXPORT_SCAN:
                    return
                continue
            if read >= scan and row["received"] < last:
                yield {"stopped": last}
                return
            read, last = read + 1, row["received"]
            if wanted.keeps(row):
                yield {**row, "name": self._name(org, row)}

    def _name(self, org: Record, row: Row) -> str:
        if "n" not in row or not org["names"] or row["received"] < org["names"]:
            return ""
        try:
            return str(self._fernet.decrypt(row["n"].encode()).decode())
        except Exception:  # noqa: BLE001 - one name no key opens must not break the feed
            return ""

    def page(self, org: Record, wanted: Filter, size: int) -> tuple[list[Row], float | None]:
        """(rows, where the next page starts). Rows recorded at one moment stay together, so
        a page can be a few longer and the next one misses none."""
        rows: list[Row] = []
        for row in self.find(org, wanted, PAGE_SCAN):
            if "stopped" in row:
                return rows, row["stopped"]
            if len(rows) >= size and row["received"] < rows[-1]["received"]:
                return rows, rows[-1]["received"]
            rows.append(row)
        return rows, None

    def actions(self, org: Record, wanted: Filter, sample: int = 1000) -> list[str]:
        """The actions to offer as a filter: those among these people's newest rows."""
        newest = islice(self.find(org, Filter(wanted.people)), sample)
        return sorted(
            {row["a"] for row in newest if "a" in row} | ({wanted.action} - {""}), key=action_label
        )

    def last_active(self, org_id: str) -> dict[tuple[str, str], float]:
        """(member, connection) -> when. PERSON stands for the person themselves."""
        out = {}
        for name, value in self.store.hgetall(f"org:seen:{org_id}").items():
            mid, _, conn = name.partition(":")
            try:
                out[mid, conn] = float(value)
            except ValueError:
                continue
        return out

    def looks(self, org_id: str, mids: Iterable[str], limit: int = 50) -> list[Row]:
        """Who looked, newest first: one row for a person's looks of one kind on one day
        (UTC), with their `count`. Of each kind up to `limit`, so that looking again and
        again does not push an export off the list."""
        groups: dict[tuple[str, str, int], Row] = {}
        for mid in mids:
            for row in self.views(org_id, mid, 2 * MAX_VIEWS):
                key = (row["by"], row["what"], int(row["received"] // (24 * 3600)))
                group = groups.setdefault(key, {**row, "count": 0})
                group["received"] = max(group["received"], row["received"])
                group["count"] += 1
        newest = sorted(groups.values(), key=lambda r: r["received"], reverse=True)
        most = [
            r
            for what in ("view", "export")
            for r in [r for r in newest if r["what"] == what][:limit]
        ]
        return sorted(most, key=lambda r: r["received"], reverse=True)

    def views(self, org_id: str, mid: str, limit: int = 50) -> list[Row]:
        """Every single look at this member's activity, newest first."""
        cutoff = self.clock() - RETENTION_DAYS * 24 * 3600
        both = [
            self._rows(f"org:{kind}:{org_id}:{mid}", cutoff, MAX_VIEWS)
            for kind in ("views", "exports")
        ]
        return list(islice(merge(*both, key=lambda r: r["received"], reverse=True), limit))

    # ---- deleting ---------------------------------------------------------------------------

    def erase(self, org_id: str, mid: str) -> None:
        for kind in LISTS:
            self.store.delete(f"org:{kind}:{org_id}:{mid}")
        for key in (f"org:seen:{org_id}", f"org:dropped:{org_id}"):
            for name in self.store.hgetall(key):
                if name.partition(":")[0] == mid:
                    self.store.hdel(key, name)

    def erase_org(self, org_id: str) -> None:
        self.store.delete(f"org:seen:{org_id}")
        self.store.delete(f"org:dropped:{org_id}")
