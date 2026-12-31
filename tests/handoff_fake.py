"""The handoff routes as the design's table has them, for tests of the command line: one record
for each handoff in a dictionary, and no more checks than the commands need to meet."""

import json
import secrets

import httpx

from botrbac_cli.handoffs import bundle
from botrbac_cli.handoffs.carry import ENCRYPTED, SEALED

BASE = "/api/terminal/handoffs/"
INSIDE = {"title", "brief", "files", "base", "summary", "claimed", "tests", "patch_sha256"}


class Refused(Exception):
    def __init__(self, status: int, code: str):
        self.status, self.code = status, code


class FakeHandoffs:
    def __init__(self):
        self.rows: dict[str, dict] = {}
        self.auto: dict | None = None
        self.auto_accept = False
        self.mode = "ask"
        self.let: list[str] = []  # files let through on the approval page
        self.waits = False  # another person's: it stays with the sender until their OK
        self.people: dict[str, tuple[str, str]] = {}  # access token -> (email, computer)
        # Set by a test to change what goes by: (action, body, answer) -> answer
        self.between = lambda action, body, answer: answer

    def handle(self, request: httpx.Request) -> httpx.Response | None:
        path = request.url.path
        if not path.startswith(BASE) or path.removeprefix(BASE) in ("key", "keys"):
            return None
        assert request.method == "POST" and request.headers["x-botrbac-signature"]
        email, computer = self.people[request.headers["authorization"].removeprefix("Bearer ")]
        action, body = path.removeprefix(BASE), json.loads(request.content)
        try:
            answer = getattr(self, f"on_{action}")(email, computer, **body)
            return httpx.Response(200, json=self.between(action, body, answer))
        except Refused as exc:
            said = {"error": exc.code, "message": f"No: {exc.code}."}
            return httpx.Response(exc.status, json=said)

    def _mine(self, email, handoff_id) -> dict:
        row = self.rows.get(handoff_id)
        if row is None or email not in (row["from"]["email"], row["to"]["email"]):
            raise Refused(404, "not_found")
        return row

    def view(self, email: str, computer: str, row: dict) -> dict:
        out = {k: v for k, v in row.items() if k not in ("pieces", "sealed")}
        mine = email == row["from"]["email"]
        if row["to"]["email"] == row["from"]["email"]:
            mine = computer != row["to"]["terminal"]
        out["yours"] = "sent" if mine else "received"
        out["protection"] = SEALED if row["sealed"] else ENCRYPTED
        out["mode"] = self.mode
        return out

    def on_create(self, email, computer, *, to, kind, sealed, parts, size, check, **more):
        assert kind == "code" and parts >= 1
        if sealed and (INSIDE & set(more) or not more.get("to_terminal")):
            raise Refused(400, "invalid_input")
        theirs = to if "@" in to else email
        there = {c: e for e, c in self.people.values()}.get(more.get("to_terminal"), theirs)
        if there != theirs:  # another person's computer: `to` has to be their address
            raise Refused(400, "invalid_input")
        handoff_id = "ho_" + secrets.token_hex(8)
        self.rows[handoff_id] = {
            "id": handoff_id, "state": "draft", "turn": 1, "kind": kind, "sealed": sealed,
            "title": more.get("title") or "Sealed handoff", "brief": more.get("brief") or "",
            "from": {"name": email, "email": email, "terminal": computer},
            "to": {"name": theirs, "email": theirs, "terminal": more.get("to_terminal")},
            "parts": parts, "size": size, "check": check, "ends_at": more.get("ends_at"),
            "auto_accepted": self.auto_accept, "pieces": {}, "history": [],
            **{k: more[k] for k in ("files", "base", "patch_sha256") if k in more},
        }  # fmt: skip
        return {"id": handoff_id, "turn": 1, "state": "draft", **self._ok(self.rows[handoff_id])}

    def _ok(self, row) -> dict:
        waits = self.waits and row["from"]["email"] != row["to"]["email"]
        return {"approve_url": f"https://bot.test/handoffs/{row['id']}"} if waits else {}

    def may_read(self, caller, asked) -> bool:
        """The keys of a person's own computers, and of the two computers of one handoff."""
        pairs = ({r["from"]["terminal"], r["to"]["terminal"]} for r in self.rows.values())
        return caller.email == asked.email or any({caller.id, asked.id} == p for p in pairs)

    def on_part(self, email, computer, *, id, turn, direction, seq, data):
        assert isinstance(data, str) and len(data) <= 512 * 1024
        row = self._mine(email, id)
        row["pieces"][direction, turn, seq] = data
        if direction == "out" and seq == row["parts"] and row["state"] == "draft":
            if sum(map(len, row["pieces"].values())) != row["size"]:
                raise Refused(400, "invalid_input")
            if not row["sealed"]:
                self._read(row)
            row["state"] = "draft" if self._ok(row) else "offered"
            return {"ok": True, "state": row["state"], **self._ok(row)}
        return {"ok": True}

    def _read(self, row) -> None:
        """What is not sealed the website reads itself: it must be what `create` said."""
        text = "".join(row["pieces"]["out", 1, n] for n in range(1, row["parts"] + 1))
        sent = bundle.load(text, allowed=self.let, secret=self.let)
        files = [{"path": c.path, "change": c.what} for c in sent.changes()]
        said = (sent.title, sent.brief, sent.base, sent.patch_sha256, files)
        if said != tuple(row[k] for k in ("title", "brief", "base", "patch_sha256", "files")):
            raise Refused(400, "not_as_said")
        if bundle.check_code(text) != row["check"]:
            raise Refused(400, "not_as_said")

    def on_get_part(self, email, computer, *, id, turn, direction, seq):
        row = self._mine(email, id)
        if (direction, turn, seq) not in row["pieces"]:
            raise Refused(404, "not_found")
        return {"data": row["pieces"][direction, turn, seq]}

    def on_list(self, email, computer):
        mine = [r for r in self.rows.values() if email in (r["from"]["email"], r["to"]["email"])]
        return {"handoffs": [self.view(email, computer, r) for r in mine], "auto": self.auto}

    def on_show(self, email, computer, *, id):
        return self.view(email, computer, self._mine(email, id))

    def _move(self, email, id, state, *before) -> dict:
        row = self._mine(email, id)
        if row["state"] not in before:
            raise Refused(409, "invalid_state")
        row["state"] = state
        return row

    def on_accept(self, email, computer, *, id, turn):
        row = self._move(email, id, "working", "offered")
        row["to"]["terminal"] = computer
        return self.view(email, computer, row)

    def on_decline(self, email, computer, *, id):
        return self.view(email, computer, self._move(email, id, "declined", "offered"))

    def on_stop(self, email, computer, *, id):
        states = ("draft", "offered", "accepted", "working", "returned")
        return self.view(email, computer, self._move(email, id, "cancelled", *states))

    def on_where(self, email, computer, *, id, isolated, checks):
        row = self._mine(email, id)
        row["where"] = {"isolated": isolated, "checks": checks}
        return self.view(email, computer, row)

    def on_return(self, email, computer, *, id, turn, parts, size, **more):
        row = self._mine(email, id)
        if row["sealed"] and INSIDE & set(more):
            raise Refused(400, "invalid_input")
        if turn != row["turn"]:
            raise Refused(409, "invalid_state")
        row = self._move(email, id, "returned", "working")
        row["result"] = {"parts": parts, "size": size, **more}
        return {**self.view(email, computer, row), **self._ok(row)}

    def on_again(self, email, computer, *, id, note):
        row = self._move(email, id, "working", "returned")
        row["turn"] += 1
        row.setdefault("sent_back", []).append({"at": "now", "note": note})
        return {**self.view(email, computer, row), **self._ok(row)}

    def on_close(self, email, computer, *, id, proof):
        row = self._move(email, id, "closed", "returned")
        row["proof"] = proof
        return self.view(email, computer, row)
