"""Organizations: people in a reporting tree, where each person can see the activity of
the people below them (org_activity.py), and nobody else's.

The one rule is in `Orgs.access`: may this person see (or manage) that person, in this
organization, at this moment? Every page, filter, export and change goes through it, and
it answers the same "not found" for an id that never was, one from another organization,
and one the caller is not above. Only a signed-in person can ask. A call made for an
assistant is refused here, whatever its access level, so no assistant can read what
managers see or change the tree.

An organization is ONE signed record, changed by compare-and-swap (store/change.py). The
permission is checked on the same version of the record that the change is written over, so
two moves at the same moment cannot make a loop between them, and a manager who was just
removed cannot finish what they started. `_check_tree` refuses to save a record without
exactly one root, or with a loop.

Joining takes the invited person's own click on a page that says who will see what. The
form carries a digest of those terms: if anything in them changed meanwhile, the page is
shown again instead.

Storage, in the shared store:
- `org:rec:<org>`       the organization: people, places, connections, invites. Signed
- `org:of:<email>`      the organizations and invites to look for a person in. A hint only:
                        what they may do is always read from the record. "in@<time>"
                        and "<org>@<time>" are written before the record is. Signed
- `org:notes:<email>`   news for a person's Inbox: moved, removed, setting changed
- `org:term:<id>`       which organization a computer is assigned to. Signed
- `oauth:org:<grant>`   the same for an assistant (a side key of the connection)
- the activity itself: org_activity.py

It needs ENCRYPTION_KEY: without it nothing is signed, and there are no organizations.
"""

import hashlib
import json
import logging
import re
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from .audit import app_tag
from .auth import current_principal
from .bridge.common import _id, counted_as
from .jsontext import json_object
from .org_activity import FORMER_DAYS, LISTS, RETENTION_DAYS, OrgActivity
from .store import usable_email
from .store.change import KeepsChangingError, change_field, change_key
from .untrusted import safe_label, visible_text

logger = logging.getLogger(__name__)

DAY = 24 * 3600
INVITE_TTL = 7 * DAY
# One record holds the whole organization, so it has a size.
MAX_MEMBERS = 250
MAX_INVITES = 250
INVITES_EACH = 25
MAX_CONNECTIONS = 50
MAX_ORGS = 10
INVITES_PER_DAY = 40
# After a no, before the same person may invite them again.
DECLINED_FOR = 30 * DAY
NAME_CHARS = 60
NOTES_MAX = 40
# Of these, how many say who can see them now: moving someone about must not push out the rest.
VIEWER_NOTES = 10
# A line in `org:of` this young may be ahead of its record.
PENDING = 600

_ORG_ID = re.compile(r"org_[A-Za-z0-9_-]{8,60}")
_ID = re.compile(r"(?:mem|inv)_[A-Za-z0-9_-]{8,60}")
APP, TERMINAL = "app", "terminal"

Record = dict[str, Any]


class OrgError(Exception):
    """Refused. The message is safe for the person who gets it."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _gone() -> OrgError:
    # One answer for an id that never was, someone else's, and one out of sight.
    return OrgError("not_found", "There is nothing here, or it is not yours to see.")


def _refuse(message: str, code: str = "refused") -> OrgError:
    return OrgError(code, message)


@dataclass(frozen=True)
class Access:
    """What `Orgs.access` allowed. `scope` holds the target and everyone below it."""

    org: Record
    me: str
    target: str
    scope: frozenset[str]

    @property
    def is_admin(self) -> bool:
        return bool(self.org["members"][self.me]["admin"])

    @property
    def is_root(self) -> bool:
        return self.org["members"][self.me]["manager"] is None


# ---- the tree (no store, no permissions) ------------------------------------------------


def node(org: Record, mid: str | None) -> Record | None:
    """A member, or someone who left and whose past activity is still kept."""
    if mid is None:
        return None
    return org["members"].get(mid) or org["former"].get(mid)


def chain(org: Record, mid: str) -> list[str]:
    """The managers above `mid`, nearest first. Someone who left is above nobody."""
    above: list[str] = []
    here = node(org, mid)
    while here is not None and here["manager"] is not None:
        manager = here["manager"]
        if manager in above or manager == mid or manager not in org["members"]:
            return []  # a damaged record shows nobody anything
        above.append(manager)
        here = org["members"][manager]
    return above


def below(org: Record, mid: str) -> frozenset[str]:
    """Everyone under `mid`, those who left included."""
    return frozenset(m for m in (*org["members"], *org["former"]) if mid in chain(org, m))


def root_of(org: Record) -> str:
    return next(mid for mid, m in org["members"].items() if m["manager"] is None)


def _check_tree(org: Record) -> None:
    members = org["members"]
    root = [mid for mid, m in members.items() if m["manager"] is None]
    if len(root) != 1 or not members[root[0]]["admin"]:
        raise _refuse("An organization always needs one person at the top.")
    if any(root[0] not in chain(org, mid) for mid in members if mid != root[0]):
        raise _refuse("That would make a loop: they already report to that person.", "cycle")
    if any(m["manager"] not in members for m in org["former"].values()):
        raise _refuse("That person’s past activity has no manager.")


def _viewers(org: Record) -> dict[str, set[str]]:
    return {mid: set(chain(org, mid)) for mid in org["members"]}


def _clean(value: Any, what: str, *, required: bool = True) -> str:
    text = safe_label(" ".join(visible_text(value).split())) if isinstance(value, str) else ""
    if required and not text:
        raise _refuse(f"Enter {what}.", "invalid_input")
    if len(text) > NAME_CHARS:
        raise _refuse(f"Use at most {NAME_CHARS} characters for {what}.", "invalid_input")
    return text


def conn_id(kind: str, ref: str) -> str:
    """How a connection is named in the record, in rows and in addresses: never its real id."""
    return app_tag(ref if kind == APP else f"terminal\x00{ref}")


def _is_in(listed: str) -> bool:
    return listed.partition("@")[0] == "in"


def pointer(org_id: str, mid: str) -> str:
    return f"{org_id}:{mid}"


class Orgs:
    def __init__(
        self,
        store: Any,
        encryption_key: str,
        *,
        notify: Callable[[str, str], Any] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self.clock = clock
        # (person, Inbox key): a push notification. It never raises.
        self.notify = notify
        self.activity = OrgActivity(store, encryption_key, self.read, clock)
        # Set by server.py: does this person hold that connection now, and what is it called?
        self.connections_of: Callable[[str], list[dict[str, str]]] = lambda _email: []
        self.set_app_org: Callable[[str, str, str | None], bool] = lambda *_: False

    # ---- the record -----------------------------------------------------------------

    @staticmethod
    def _key(org_id: str) -> str:
        return f"org:rec:{org_id}"

    @staticmethod
    def _parse(org_id: str, raw: str | None) -> Record | None:
        try:
            org = json.loads(raw) if raw else None
        except ValueError:
            return None
        if not isinstance(org, dict) or org.get("id") != org_id or org.get("deleted"):
            return None
        return org

    def _raw(self, org_id: str) -> Record | None:
        """The record, also of an organization whose deletion was not finished."""
        try:
            org = json.loads(self.store.get(self._key(org_id)) or "null")
        except ValueError:
            return None
        return org if isinstance(org, dict) and org.get("id") == org_id else None

    def read(self, org_id: Any) -> Record | None:
        """The record itself, with no check. Pages use `access`. Whoever left more than
        FORMER_DAYS ago is not in it, whether or not the daily sweep has been by."""
        org = self._stored(org_id)
        if org is not None:
            org["former"] = {m: f for m, f in org["former"].items() if not self._over(f)}
        return org

    def _stored(self, org_id: Any) -> Record | None:
        if not isinstance(org_id, str) or not _ORG_ID.fullmatch(org_id):
            return None
        return self._parse(org_id, self.store.get(self._key(org_id)))

    def _over(self, former: Record) -> bool:
        return bool(former["left"] <= self.clock() - FORMER_DAYS * DAY)

    @staticmethod
    def _member(org: Record, email: str) -> str | None:
        return next((mid for mid, m in org["members"].items() if m["email"] == email), None)

    # ---- the check ------------------------------------------------------------------

    def access(
        self, viewer: str, org_id: Any, target: str | None = None, *, manage: bool = False
    ) -> Access:
        """The one check (see the module docstring). `target` None is the viewer's own
        place. `manage`: to change that person, which takes an admin above them."""
        return self._check(viewer, self.read(org_id), target, manage)

    def _check(self, viewer: str, org: Record | None, target: str | None, manage: bool) -> Access:
        if current_principal.get() is not None or not viewer or org is None:
            raise _gone()
        me = self._member(org, viewer)
        if me is None:
            raise _gone()
        whom = me if target is None else target
        if whom != me and (node(org, whom) is None or me not in chain(org, whom)):
            raise _gone()
        allowed = Access(org, me, whom, below(org, whom) | {whom})
        if manage and (whom == me or whom not in org["members"] or not allowed.is_admin):
            raise _refuse("Only an admin above this person can change that.", "forbidden")
        return allowed

    def _under(self, viewer: str, org: Record | None, manager: str) -> Access:
        """For a place someone is put in: under the caller, or under someone below them."""
        found = self._check(viewer, org, manager, False)
        if not found.is_admin:
            raise _refuse("Only an admin can do that.", "forbidden")
        if manager not in found.org["members"]:
            raise _gone()
        return found

    def _edit(self, org_id: Any, change: Callable[[Record], None]) -> Record:
        """Save what `change` made of the record. It runs on the version that is written
        over, and again if someone else was first, so its checks are never out of date."""
        if not isinstance(org_id, str) or not _ORG_ID.fullmatch(org_id):
            raise _gone()
        before: list[Record] = []

        def edit(raw: str | None) -> str:
            org = self._parse(org_id, raw)
            old = self._parse(org_id, raw)
            if org is None or old is None:
                raise _gone()
            self._drop_old(org)
            change(org)
            _check_tree(org)
            before[:] = [old]
            return json.dumps(org, separators=(",", ":"))

        try:
            saved = change_key(self.store, self._key(org_id), edit)
        except KeepsChangingError:
            raise _refuse("The organization was just changed. Try again.", "retry") from None
        org = json_object(saved or "{}")
        self._tell_new_viewers(before[0], org)
        return org

    def _drop_old(self, org: Record) -> None:
        now = self.clock()
        org["invites"] = {i: v for i, v in org["invites"].items() if v["expires"] > now}
        for member in org["members"].values():
            conns = member["conns"]
            for cid in [
                c for c, v in conns.items() if (v["ended"] or now) <= now - RETENTION_DAYS * DAY
            ]:
                del conns[cid]

    # ---- news for the Inbox -----------------------------------------------------------

    def _note(self, email: str, org: Record, what: str, **facts: Any) -> None:
        """Best effort: the change it tells of is made either way. `who` holds member ids:
        no address of another person is kept in somebody's news."""
        row = {
            "id": _id("orn"),
            "at": self.clock(),
            "what": what,
            "org": org["id"],
            "name": org["name"],
            **facts,
        }
        try:
            if what == "viewers":
                self._drop_viewer_notes(email)
            self.store.lpush(f"org:notes:{email}", json.dumps(row, separators=(",", ":")))
            self.store.ltrim(f"org:notes:{email}", 0, NOTES_MAX - 1)
        except Exception:
            logger.exception("a note about an organization was not saved")
            return
        if self.notify is not None:
            self.notify(email, f"org:{row['id']}")

    def _drop_viewer_notes(self, email: str) -> None:
        key = f"org:notes:{email}"
        rows = self.store.lrange(key, 0, NOTES_MAX - 1)
        for old in [r for r in rows if json_object(r).get("what") == "viewers"][VIEWER_NOTES - 1 :]:
            self.store.lrem(key, old)

    def _tell_new_viewers(self, old: Record, new: Record) -> None:
        """Whoever can be seen by someone they could not be seen by before is told."""
        was = _viewers(old)
        for mid, now in _viewers(new).items():
            if mid in was and now - was[mid]:
                self._note(new["members"][mid]["email"], new, "viewers", who=sorted(now - was[mid]))

    def notes(self, email: str) -> list[dict[str, Any]]:
        """The news of `email`, newest first, `who` as addresses."""
        out: list[dict[str, Any]] = []
        orgs: dict[str, Record | None] = {}
        for raw in self.store.lrange(f"org:notes:{email}", 0, NOTES_MAX - 1):
            try:
                row = json.loads(raw)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("at", 0) > self.clock() - RETENTION_DAYS * DAY:
                if row.get("who"):
                    if row["org"] not in orgs:
                        orgs[row["org"]] = self.read(row["org"])
                    org = orgs[row["org"]] or {"members": {}, "former": {}}
                    row["who"] = [
                        (node(org, m) or {"email": "Someone"})["email"] for m in row["who"]
                    ]
                out.append(row)
        return out

    # ---- one person's organizations ---------------------------------------------------

    def mine(self, email: str) -> tuple[list[Access], list[dict[str, Any]]]:
        """(the organizations this person is in, the invites waiting for them)."""
        listed = self.store.hgetall(f"org:of:{email}")
        orgs, invites = [], []
        for name, value in listed.items():
            try:
                if name.startswith("inv_"):
                    invites.append(self.invite(email, name))
                else:
                    orgs.append(self.access(email, name))
            except OrgError:
                if not self._pending(value) and (
                    name.startswith("inv_") or self._left_long_ago(email, name)
                ):
                    self.store.hdel(f"org:of:{email}", name)
        orgs.sort(key=lambda a: a.org["name"].casefold())
        return orgs, invites

    def _pending(self, value: str) -> bool:
        """Written before its record, just now: the record may be on its way."""
        at = value.partition("@")[2]
        return at.isdigit() and int(at) > self.clock() - PENDING

    def _ahead(self, value: str) -> str:
        return f"{value}@{int(self.clock())}"

    def past(self, email: str, org_id: Any) -> tuple[Record, list[str]]:
        """Places `email` had in an organization, newest first, while what they did there is
        kept. It shows them who can still see it and who looked, and nothing else."""
        org = self.read(org_id)
        if current_principal.get() is not None or not email or org is None:
            raise _gone()
        mine = [(f["left"], mid) for mid, f in org["former"].items() if f["email"] == email]
        if not mine:
            raise _gone()
        return org, [mid for _, mid in sorted(mine, reverse=True)]

    def left(self, email: str) -> list[tuple[Record, list[str]]]:
        """The organizations this person is no longer in, for as long as `past` has them."""
        out = []
        for org_id, value in self.store.hgetall(f"org:of:{email}").items():
            if value == "left":
                try:
                    out.append(self.past(email, org_id))
                except OrgError:
                    continue
        return out

    def _left_long_ago(self, email: str, org_id: str) -> bool:
        """Nothing about them is left in that record, so it need not be looked in again."""
        org = self.read(org_id)
        return org is None or not any(
            m["email"] == email for m in (*org["members"].values(), *org["former"].values())
        )

    def waiting_count(self, email: str) -> int:
        """Invites to answer, for the Inbox count."""
        listed = self.store.hgetall(f"org:of:{email}")
        return self._waiting(email, listed)

    def _waiting(self, email: str, listed: Mapping[str, str]) -> int:
        count = 0
        for name in listed:
            if name.startswith("inv_"):
                try:
                    self.invite(email, name)
                    count += 1
                except OrgError:
                    continue
        return count

    def menu(self, email: str) -> tuple[bool, int]:
        """(show the menu item, invites waiting). One read for someone in none."""
        listed = self.store.hgetall(f"org:of:{email}")
        waiting = self._waiting(email, listed)
        return bool(waiting) or any(map(_is_in, listed.values())), waiting

    def create(self, email: str, name: Any, title: Any) -> str:
        if current_principal.get() is not None or not usable_email(email):
            raise _gone()
        clean, level = _clean(name, "a name"), _clean(title, "your title", required=False)
        if sum(map(_is_in, self.store.hgetall(f"org:of:{email}").values())) >= MAX_ORGS:
            raise _refuse(f"You can be in at most {MAX_ORGS} organizations.")
        org_id, mid = _id("org"), _id("mem")
        org = {
            "id": org_id,
            "name": clean,
            "created": self.clock(),
            # File names and email subjects: 0 is hidden, else since when they are shown.
            "names": 0,
            # Changes with `names`: the code of an item is another one in each period, so a
            # name that was shown does not name what was done while names were hidden.
            "period": _id("per"),
            "members": {mid: self._new_member(email, None, level, True)},
            "former": {},
            "invites": {},
        }
        _check_tree(org)
        self.store.hset(f"org:of:{email}", org_id, self._ahead("in"))
        self.store.set(self._key(org_id), json.dumps(org, separators=(",", ":")))
        self.store.hset(f"org:of:{email}", org_id, "in")
        self.activity.person(org, mid, "org_create")
        return org_id

    def _new_member(self, email: str, manager: str | None, title: str, admin: bool) -> Record:
        return {
            "email": email,
            "manager": manager,
            "title": title,
            "admin": admin,
            "joined": self.clock(),
            "conns": {},
        }

    # ---- inviting and joining ---------------------------------------------------------

    def send_invite(
        self, viewer: str, org_id: Any, to: Any, manager: Any, title: Any, admin: bool
    ) -> str:
        """An invite for one address. Whether that address has an account, or is somewhere
        in the tree the caller cannot see, is never said."""
        email = to.strip().lower() if isinstance(to, str) else ""
        if not usable_email(email) or len(email) > 200:
            raise _refuse("Enter their email address.", "invalid_input")
        level = _clean(title, "their title", required=False)
        found = self._under(viewer, self.read(org_id), str(manager))
        if self.store.get(self._no_key(str(org_id), found.me, email)):
            raise _refuse("They did not join. You can invite them again 30 days after that.")
        day = int(self.clock() // DAY)
        spent = self.store.incr(f"rl:orginvite:{counted_as(viewer)}:{day}", ex=DAY + 60)
        if int(spent) > INVITES_PER_DAY:
            raise _refuse("That is enough invites for today. Try again tomorrow.")
        invite_id = _id("inv")

        def change(org: Record) -> None:
            seen = self._under(viewer, org, str(manager))
            mine = below(org, seen.me) | {seen.me}
            known = self._member(org, email)
            if known in mine:
                raise _refuse("They are already in this organization.")
            for old in [
                i for i, v in org["invites"].items() if v["to"] == email and v["manager"] in mine
            ]:
                del org["invites"][old]  # a new invite takes the old one's place
            if sum(1 for v in org["invites"].values() if v["by"] == seen.me) >= INVITES_EACH:
                raise _refuse(f"At most {INVITES_EACH} of your invites can wait at once.")
            if len(org["invites"]) >= MAX_INVITES:
                raise _refuse("Too many invites are waiting in this organization.")
            org["invites"][invite_id] = {
                "to": email,
                "manager": str(manager),
                "by": seen.me,
                "title": level,
                "admin": bool(admin),
                "sent": self.clock(),
                "expires": self.clock() + INVITE_TTL,
            }

        self.store.hset(f"org:of:{email}", invite_id, self._ahead(str(org_id)))
        org = self._edit(org_id, change)
        self.store.hset(f"org:of:{email}", invite_id, str(org_id))
        self.activity.person(org, str(self._member(org, viewer)), "org_invite", invite_id)
        if self.notify is not None:
            self.notify(email, f"org:{invite_id}")
        return invite_id

    @staticmethod
    def _no_key(org_id: str, inviter: str, email: str) -> str:
        return f"rl:orginvite:no:{org_id}:{inviter}:{counted_as(email)}"

    def cancel_invite(self, viewer: str, org_id: Any, invite_id: Any) -> None:
        gone: list[str] = []

        def change(org: Record) -> None:
            invite = org["invites"].get(invite_id)
            if invite is None:
                raise _gone()
            self._under(viewer, org, invite["manager"])
            del org["invites"][invite_id]
            gone[:] = [invite["to"]]

        org = self._edit(org_id, change)
        self.store.hdel(f"org:of:{gone[0]}", str(invite_id))
        self.activity.person(org, str(self._member(org, viewer)), "org_cancel_invite")

    def _open_invite(self, org: Record | None, email: str, invite_id: str) -> Record:
        """The invite, while it is for this person and whoever sent it may still send it."""
        invite = org["invites"].get(invite_id) if org is not None else None
        if (
            org is None
            or invite is None
            or invite["to"] != email
            or invite["expires"] <= self.clock()
            or current_principal.get() is not None
        ):
            raise _gone()
        by, manager = org["members"].get(invite["by"]), invite["manager"]
        if (
            by is None
            or not by["admin"]
            or manager not in org["members"]
            or (manager != invite["by"] and invite["by"] not in chain(org, manager))
        ):
            raise _gone()
        return dict(invite)

    def invite(self, email: str, invite_id: Any) -> dict[str, Any]:
        """What the invite page says, for the invited person only: exactly who will see
        what. `terms` is a digest of all of it."""
        if not isinstance(invite_id, str) or not _ID.fullmatch(invite_id):
            raise _gone()
        listed = self.store.hget(f"org:of:{email}", invite_id) or ""
        org = self.read(listed.partition("@")[0])
        return self._terms(org, email, invite_id)

    def _terms(self, org: Record | None, email: str, invite_id: str) -> dict[str, Any]:
        invite = self._open_invite(org, email, invite_id)
        assert org is not None
        viewers = [
            {"email": org["members"][m]["email"], "title": org["members"][m]["title"]}
            for m in (invite["manager"], *chain(org, invite["manager"]))
        ]
        shown = {
            "id": invite_id,
            "org": org["name"],
            "by": org["members"][invite["by"]]["email"],
            "title": invite["title"],
            "admin": invite["admin"],
            "viewers": viewers,
            "names": bool(org["names"]),
            "keep_days": RETENTION_DAYS,
            "after_days": FORMER_DAYS,
        }
        digest = hashlib.sha256(json.dumps(shown, sort_keys=True).encode()).hexdigest()
        return {
            **shown,
            "terms": digest,
            "org_id": org["id"],
            "member": self._member(org, email) is not None,
            "sent": invite["sent"],
            "expires": invite["expires"],
        }

    def accept(self, email: str, invite_id: Any, terms: Any) -> str:
        found = self.invite(email, invite_id)
        org_id = found["org_id"]
        mid = _id("mem")
        listed = self.store.hgetall(f"org:of:{email}")
        if sum(map(_is_in, listed.values())) >= MAX_ORGS:
            raise _refuse(f"You can be in at most {MAX_ORGS} organizations.")

        def change(org: Record) -> None:
            now = self._terms(org, email, str(invite_id))
            if now["member"]:
                raise _refuse("You are already in this organization.")
            if now["terms"] != terms:
                raise _refuse("This invite just changed. Read it again.", "terms_changed")
            if len(org["members"]) >= MAX_MEMBERS:
                raise _refuse("This organization is full.")
            invite = org["invites"].pop(invite_id)
            member = self._new_member(email, invite["manager"], invite["title"], invite["admin"])
            org["members"][mid] = {**member, "invite": invite_id}

        # The hint first: a record nobody can find would leave them seen and not knowing.
        ahead, before = self._ahead("in"), listed.get(org_id)
        change_field(
            self.store, f"org:of:{email}", org_id, lambda old: None if old == "in" else ahead
        )
        try:
            org = self._edit(org_id, change)
        except OrgError:
            if before == "left":  # still out, and still to be shown who looked
                change_field(
                    self.store,
                    f"org:of:{email}",
                    org_id,
                    lambda now: "left" if now == ahead else None,
                )
            raise
        # Unless they were removed again in between.
        change_field(
            self.store, f"org:of:{email}", org_id, lambda now: None if now == "left" else "in"
        )
        self.store.hdel(f"org:of:{email}", str(invite_id))
        self.activity.person(org, mid, "org_join")
        manager = org["members"][org["members"][mid]["manager"]]["email"]
        self._note(manager, org, "joined", who=[mid])
        return str(org_id)

    def decline(self, email: str, invite_id: Any) -> None:
        found = self.invite(email, invite_id)

        by: list[str] = []

        def change(org: Record) -> None:
            by[:] = [self._open_invite(org, email, str(invite_id))["by"]]
            del org["invites"][invite_id]

        self._edit(found["org_id"], change)
        self.store.set(self._no_key(found["org_id"], by[0], email), "1", ex=DECLINED_FOR)
        self.store.hdel(f"org:of:{email}", str(invite_id))

    # ---- changing the tree --------------------------------------------------------------

    def move(self, viewer: str, org_id: Any, target: str, manager: str) -> None:
        """`target` and everyone under them, to a new manager."""

        def change(org: Record) -> None:
            self._check(viewer, org, target, True)
            self._under(viewer, org, manager)
            org["members"][target]["manager"] = manager

        org = self._edit(org_id, change)
        self.activity.person(org, str(self._member(org, viewer)), "org_move", target)

    def describe_member(
        self, viewer: str, org_id: Any, target: str, title: Any, admin: bool
    ) -> None:
        level = _clean(title, "a title", required=False)

        def change(org: Record) -> None:
            self._check(viewer, org, target, True)
            org["members"][target].update(title=level, admin=bool(admin))

        org = self._edit(org_id, change)
        self.activity.person(org, str(self._member(org, viewer)), "org_edit_member", target)

    def _take_out(self, org: Record, mid: str) -> Record:
        """`mid` leaves: their reports, their invites' places and whoever left from under
        them go to their manager, who also keeps sight of what they did until it is old."""
        member = org["members"].pop(mid)
        up = member["manager"]
        for other in (*org["members"].values(), *org["former"].values()):
            if other["manager"] == mid:
                other["manager"] = up
        for invite_id, invite in list(org["invites"].items()):
            if invite["by"] == mid:
                del org["invites"][invite_id]
            elif invite["manager"] == mid:
                invite["manager"] = up
        now = self.clock()
        for conn in member["conns"].values():
            conn["ended"] = conn["ended"] or now
        org["former"][mid] = {**member, "admin": False, "left": now}
        return dict(member)

    def _let_go(self, member: Record, org_id: str) -> None:
        """After someone left. Nothing new is recorded already (the record says so)."""
        for conn in member["conns"].values():
            self._point(member["email"], conn, None)
        self.store.hset(f"org:of:{member['email']}", org_id, "left")

    def remove(self, viewer: str, org_id: Any, target: str) -> str:
        out: list[Record] = []

        def change(org: Record) -> None:
            self._check(viewer, org, target, True)
            out[:] = [self._take_out(org, target)]

        org = self._edit(org_id, change)
        self._let_go(out[0], org["id"])
        self.activity.person(org, str(self._member(org, viewer)), "org_remove", target)
        self._note(out[0]["email"], org, "removed")
        return str(out[0]["email"])

    def leave(self, email: str, org_id: Any) -> None:
        out: list[tuple[str, Record]] = []

        def change(org: Record) -> None:
            seen = self._check(email, org, None, False)
            if seen.is_root:
                raise _refuse("Hand over the top place first, or delete the organization.")
            out[:] = [(seen.me, self._take_out(org, seen.me))]

        org = self._edit(org_id, change)
        mid, member = out[0]
        self._let_go(member, org["id"])
        self.activity.person(org, mid, "org_leave")

    # ---- the top of the tree --------------------------------------------------------------

    def _root(self, viewer: str, org: Record) -> Access:
        seen = self._check(viewer, org, None, False)
        if not seen.is_root:
            raise _refuse("Only the person at the top can do that.", "forbidden")
        return seen

    @staticmethod
    def _put_on_top(org: Record, new: str) -> None:
        old = root_of(org)
        org["members"][new].update(manager=None, admin=True)
        org["members"][old]["manager"] = new

    def hand_over(self, viewer: str, org_id: Any, target: str) -> None:
        """`target` takes the top place, and the old root reports to them."""

        def change(org: Record) -> None:
            self._root(viewer, org)
            self._check(viewer, org, target, True)
            self._put_on_top(org, target)

        org = self._edit(org_id, change)
        self._note(org["members"][target]["email"], org, "on_top")
        self.activity.person(org, str(self._member(org, viewer)), "org_hand_over", target)

    def settings(self, viewer: str, org_id: Any, name: Any, title: Any, names: bool) -> None:
        clean, level = _clean(name, "a name"), _clean(title, "your title", required=False)
        changed: list[bool] = []

        def change(org: Record) -> None:
            seen = self._root(viewer, org)
            changed[:] = [bool(org["names"]) != names]
            org["name"] = clean
            org["members"][seen.me]["title"] = level
            if changed[0]:
                org["names"] = self.clock() if names else 0
                org["period"] = _id("per")

        org = self._edit(org_id, change)
        mid = str(self._member(org, viewer))
        self.activity.person(org, mid, "org_settings")
        if changed[0]:
            self.activity.person(org, mid, "org_names_on" if names else "org_names_off")
            for member in org["members"].values():
                self._note(member["email"], org, "names_on" if names else "names_off")

    def delete(self, viewer: str, org_id: Any) -> None:
        """The organization, everyone's place in it and all of its activity."""
        last: list[Record] = []

        def change(org: Record) -> None:
            self._root(viewer, org)
            last[:] = [json_object(json.dumps(org))]
            org["deleted"] = self.clock()  # from here on nothing is seen or recorded

        self._edit(org_id, change)
        self._delete(last[0], viewer)

    def _wipe(self, org: Record) -> None:
        """All that is kept of an organization already marked as deleted. The record goes
        last: if this stops halfway, the next clean-up starts from it."""
        for mid, member in {**org["members"], **org["former"]}.items():
            for conn in member["conns"].values():
                self._point(member["email"], conn, None)
            self.activity.erase(org["id"], mid)
            self.store.hdel(f"org:of:{member['email']}", org["id"])
        for invite_id, invite in org["invites"].items():
            self.store.hdel(f"org:of:{invite['to']}", invite_id)
        self.activity.erase_org(org["id"])
        self.store.delete(self._key(org["id"]))

    def _delete(self, org: Record, by: str) -> None:
        self._wipe(org)
        for member in org["members"].values():
            if member["email"] != by:
                self._note(member["email"], org, "deleted")

    # ---- which connections count ------------------------------------------------------------

    def _point(self, email: str, conn: Record, to: str | None) -> bool:
        """The pointer a call finds its organization by. The record has the last word."""
        if conn["kind"] == APP:
            return self.set_app_org(email, conn["ref"], to)
        key = f"org:term:{conn['ref']}"
        if to is None:
            self.store.delete(key)
        else:
            self.store.set(key, to)
        return True

    def assign(self, email: str, org_id: Any, conn: Any) -> str:
        """From now on, what this connection does is recorded for the organization."""
        held = next((c for c in self.connections_of(email) if c["id"] == conn), None)
        if held is None:
            raise _gone()
        elsewhere = [
            a.org["name"]
            for a in self.mine(email)[0]
            if a.org["id"] != org_id and self._live(a.org["members"][a.me], held["id"])
        ]
        if elsewhere:
            raise _refuse(f"It is assigned to {elsewhere[0]}. Remove it there first.")
        now = self.clock()

        def change(org: Record) -> None:
            seen = self._check(email, org, None, False)
            conns = org["members"][seen.me]["conns"]
            if held["id"] not in conns and len(conns) >= MAX_CONNECTIONS:
                raise _refuse(f"At most {MAX_CONNECTIONS} connections can be assigned.")
            conns[held["id"]] = {
                "kind": held["kind"],
                "ref": held["ref"],
                "name": safe_label(held["name"], NAME_CHARS),
                "since": now,
                "ended": 0,
            }

        org = self._edit(org_id, change)
        mid = str(self._member(org, email))
        self._point(email, held, pointer(org["id"], mid))
        self.activity.person(org, mid, "org_assign", conn=held["id"])
        return held["name"]

    @staticmethod
    def _live(member: Record, conn: str) -> bool:
        return conn in member["conns"] and not member["conns"][conn]["ended"]

    def unassign(self, email: str, org_id: Any, conn: Any) -> str:
        out: list[Record] = []

        def change(org: Record) -> None:
            seen = self._check(email, org, None, False)
            member = org["members"][seen.me]
            if not isinstance(conn, str) or not self._live(member, conn):
                raise _gone()
            member["conns"][conn]["ended"] = self.clock()
            out[:] = [member["conns"][conn]]

        org = self._edit(org_id, change)
        self._point(email, out[0], None)
        self.activity.person(org, str(self._member(org, email)), "org_unassign", conn=conn)
        return str(out[0]["name"])

    def app_ended(self, email: str, grant_id: str) -> None:
        self.connection_ended(email, APP, grant_id)

    def computer_ended(self, email: str, terminal_id: str) -> None:
        self.connection_ended(email, TERMINAL, terminal_id)

    def connection_ended(self, email: str, kind: str, ref: str) -> None:
        """The person disconnected it, or it ended by itself. Its row stays, as ended."""
        cid = conn_id(kind, ref)
        if kind == TERMINAL:
            self.store.delete(f"org:term:{ref}")
        for org_id, state in self.store.hgetall(f"org:of:{email}").items():
            org = self.read(org_id) if _is_in(state) else None
            mid = self._member(org, email) if org is not None else None
            if org is None or mid is None or not self._live(org["members"][mid], cid):
                continue

            def change(now: Record, mid: str = mid) -> None:
                member = now["members"].get(mid)
                if member is not None and self._live(member, cid):
                    member["conns"][cid]["ended"] = self.clock()

            self._edit(org_id, change)

    # ---- clean-up and deleting an account -----------------------------------------------------

    def sweep(self, keys: Iterable[str]) -> int:
        """Daily: what is past its time goes, also where nobody looks any more. `keys`: all
        that start with "org:"."""
        done, names = 0, list(keys)
        for org_id in [k.removeprefix("org:rec:") for k in names if k.startswith("org:rec:")]:
            raw = self._raw(org_id)
            if raw is not None and raw.get("deleted"):
                self._wipe(raw)
            org = self._stored(org_id)
            if org is None:
                continue
            old = {mid: f["email"] for mid, f in org["former"].items() if self._over(f)}
            # The rows first: a record that forgot them could not find them again.
            for mid in old:
                self.activity.erase(org_id, mid)
                done += 1

            def change(now: Record, old: dict[str, str] = old) -> None:
                now["former"] = {m: f for m, f in now["former"].items() if m not in old}

            try:
                kept = self._edit(org_id, change)
            except OrgError:
                # Deleted meanwhile, or damaged: the others still get their turn.
                logger.warning("an organization was left out of the daily clean-up")
                continue
            here = {m["email"] for m in (*kept["members"].values(), *kept["former"].values())}
            for email in set(old.values()) - here:
                self.store.hdel(f"org:of:{email}", org_id)
            for mid in (*kept["members"], *kept["former"]):
                self.activity.trim(org_id, mid)
        self._drop_strays(names)
        return done

    def _drop_strays(self, keys: list[str]) -> None:
        """Activity of nobody: written while its person or organization was being deleted.
        A record that is there and cannot be read (another ENCRYPTION_KEY) loses nothing."""
        there = {k for k in keys if k.startswith("org:rec:")}
        known: dict[str, set[str]] = {}
        for key in keys:
            kind, _, rest = key.removeprefix("org:").partition(":")
            org_id, _, mid = rest.partition(":")
            if kind not in LISTS and kind not in ("seen", "dropped"):
                continue
            if org_id not in known:
                org = self._raw(org_id)
                if org is None and self._key(org_id) in there:
                    continue
                known[org_id] = {"", *org["members"], *org["former"]} if org else set()
            if mid not in known[org_id]:
                self.store.delete(key)

    def forget(self, email: str, keys: Iterable[str] = ()) -> int:
        """The account is being deleted: their places, invites and activity go now, not
        when they are old. If they were at the top, the person under them who has been
        there longest (an admin, if one is) takes the place, so nobody is left without a
        root; alone, the organization goes with them.

        `keys` names organizations to look in besides those listed for them, in case the
        list missed one. One that fails does not stop the others, and is raised at the end."""
        listed = self.store.hgetall(f"org:of:{email}")
        ids = [v.partition("@")[0] if n.startswith("inv_") else n for n, v in listed.items()]
        ids += [k.removeprefix("org:rec:") for k in keys if k.startswith("org:rec:")]
        done, failed = 0, None
        for org_id in dict.fromkeys(ids):
            try:
                done += self._forget_in(org_id, email)
            except Exception as exc:  # noqa: BLE001 - raised below, after the others
                failed = failed or exc
        if failed is not None:
            raise failed
        return done

    def _forget_in(self, org_id: str, email: str) -> int:
        org = self._raw(org_id)
        if org is None:
            return 0
        people = {**org["members"], **org["former"]}
        own = [mid for mid, m in people.items() if m["email"] == email]
        if not own and all(v["to"] != email for v in org["invites"].values()):
            return 0
        if org.get("deleted"):
            self._wipe(org)
            return 1
        # Before the record forgets them: if this fails, they can still be found.
        for mid in own:
            self.activity.erase(org_id, mid)
        gone: dict[str, Record] = {}
        last: list[Record] = []

        def change(now: Record) -> None:
            gone.clear()
            last.clear()
            if [m["email"] for m in now["members"].values()] == [email]:
                last.append(json_object(json.dumps(now)))
                now["deleted"] = self.clock()
                return
            now["invites"] = {i: v for i, v in now["invites"].items() if v["to"] != email}
            mid = self._member(now, email)
            if mid is not None:
                if now["members"][mid]["manager"] is None:
                    self._put_on_top(now, self._successor(now, mid))
                self._take_out(now, mid)
            for old in [m for m, f in now["former"].items() if f["email"] == email]:
                gone[old] = now["former"].pop(old)

        for tries_left in (4, 3, 2, 1, 0):
            try:
                self._edit(org_id, change)
                break
            except OrgError as exc:
                if exc.code != "retry" or not tries_left:
                    raise
        if last:
            self._delete(last[0], email)
        for mid, member in gone.items():
            for conn in member["conns"].values():
                self._point(email, conn, None)
            self.activity.erase(org_id, mid)
        return 1

    @staticmethod
    def _successor(org: Record, root: str) -> str:
        reports = [(m["joined"], mid) for mid, m in org["members"].items() if m["manager"] == root]
        admins = [r for r in reports if org["members"][r[1]]["admin"]]
        if not (admins or reports):
            raise _refuse("There is nobody to hand over to.")
        return min(admins or reports)[1]
