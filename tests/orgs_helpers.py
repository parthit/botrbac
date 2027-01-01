"""Two organizations for the tests, with an assistant at every level.

Acme, five levels deep:             Globex:
    root                                gtop
      dir                                 gmid
        lead                                gworker
          dev
            junior
      dir2
        lead2
"""

from contextlib import contextmanager

from cryptography.fernet import Fernet

from botrbac_server.audit import app_tag
from botrbac_server.auth import Principal, current_actor, current_principal
from botrbac_server.org_activity import call_about, note_call, note_result
from botrbac_server.orgs import APP, Orgs, conn_id

# person -> (organization, manager, title, admin)
TREE = {
    "root": ("Acme", None, "Owner", True),
    "dir": ("Acme", "root", "Director", True),
    "lead": ("Acme", "dir", "Lead", True),
    "dev": ("Acme", "lead", "Dev", False),
    "junior": ("Acme", "dev", "", False),
    "dir2": ("Acme", "root", "Director", True),
    "lead2": ("Acme", "dir2", "Lead", False),
    "gtop": ("Globex", None, "Boss", True),
    "gmid": ("Globex", "gtop", "", True),
    "gworker": ("Globex", "gmid", "", False),
}
BELOW = {
    "root": {"dir", "lead", "dev", "junior", "dir2", "lead2"},
    "dir": {"lead", "dev", "junior"},
    "lead": {"dev", "junior"},
    "dev": {"junior"},
    "dir2": {"lead2"},
    "gtop": {"gmid", "gworker"},
    "gmid": {"gworker"},
}
PAIRS = [(v, t) for v in TREE for t in TREE]


def mail(who: str) -> str:
    return f"{who}@example.com"


def may_see(viewer: str, target: str) -> bool:
    return viewer == target or target in BELOW.get(viewer, set())


class Seeded:
    """The two organizations on a plain store, with no web app."""

    def __init__(self, store, clock) -> None:
        self.store, self.clock = store, clock
        self.key = Fernet.generate_key().decode()
        self.told: list[tuple[str, str]] = []
        self.orgs = Orgs(
            store, self.key, notify=lambda who, item: self.told.append((who, item)), clock=clock
        )
        self.pointers: dict[str, str | None] = {}
        self.orgs.connections_of = lambda email: [
            {"id": conn_id(APP, email), "kind": APP, "ref": email, "name": f"Bot of {email}"}
        ]
        self.orgs.set_app_org = self._point
        self.org: dict[str, str] = {}
        self.mid: dict[str, str] = {}
        for who, (org, manager, title, admin) in TREE.items():
            if manager is None:
                self.org[org] = self.orgs.create(mail(who), org, title)
            else:
                self.join(who, manager, title, admin)
            clock.advance(1)
            self.mid[who] = self.orgs.access(mail(who), self.org[org]).me
            self.orgs.assign(mail(who), self.org[org], conn_id(APP, mail(who)))

    def _point(self, _email: str, ref: str, to: str | None) -> bool:
        self.pointers[ref] = to
        return True

    def org_of(self, who: str) -> str:
        return self.org[TREE[who][0]]

    def join(self, who: str, manager: str, title: str = "", admin: bool = False) -> str:
        org = self.org_of(manager)
        top = next(w for w, t in TREE.items() if t[0] == TREE[manager][0] and t[1] is None)
        invite = self.orgs.send_invite(mail(top), org, mail(who), self.mid[manager], title, admin)
        terms = self.orgs.invite(mail(who), invite)["terms"]
        self.orgs.accept(mail(who), invite, terms)
        return invite

    def record(self, who: str):
        return self.orgs.read(self.org_of(who))

    @contextmanager
    def calling(self, who: str, pointer: str | None = None):
        """Inside a call made by this person's assistant."""
        to = pointer if pointer is not None else self.pointers.get(mail(who))
        principal = Principal("oauth:Bot", "admin", email=mail(who), org=to)
        tokens = (
            current_principal.set(principal),
            current_actor.set(mail(who)),
            call_about.set(None),
        )
        try:
            yield
        finally:
            for var, token in zip(
                (current_principal, current_actor, call_about), tokens, strict=True
            ):
                var.reset(token)

    def call(
        self,
        who: str,
        tool: str = "read_file",
        decision: str = "allow",
        *,
        args: dict | None = None,
        result: dict | None = None,
        pointer: str | None = None,
        **extra,
    ) -> None:
        with self.calling(who, pointer):
            note_call(args or {"file_id": "drive-id-1"})
            if result is not None:
                note_result(tool, result)
            self.orgs.activity.record_call(
                {
                    "event": "tool_call",
                    "tool": tool,
                    "decision": decision,
                    "app": app_tag(mail(who)),
                    "reason": "private reason",
                    **(args or {"file_id": "drive-id-1"}),
                    **extra,
                }
            )
