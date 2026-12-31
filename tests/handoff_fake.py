"""The handoff routes as the design's table has them, for tests of the command line: one record
for each handoff in a dictionary, and no more checks than the commands need to meet."""

import json
import secrets

import httpx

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
        theirs = next((e for e, c in self.people.values() if to in (e, c)), to)
        handoff_id = "ho_" + secrets.token_hex(8)
        self.rows[handoff_id] = {
            "id": handoff_id, "state": "offered", "turn": 1, "kind": kind, "sealed": sealed,
            "title": more.get("title") or "Sealed handoff", "brief": more.get("brief") or "",
            "from": {"name": email, "email": email, "terminal": computer},
            "to": {"name": theirs, "email": theirs, "terminal": more.get("to_terminal")},
            "parts": parts, "size": size, "check": check, "ends_at": more.get("ends_at"),
            "auto_accepted": self.auto_accept, "pieces": {}, "history": [],
        }  # fmt: skip
        return {"id": handoff_id, "turn": 1, "state": "offered"}

    def on_part(self, email, computer, *, id, turn, direction, seq, data):
        assert isinstance(data, str) and len(data) <= 512 * 1024
        self._mine(email, id)["pieces"][direction, turn, seq] = data
        return {"ok": True}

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
        return self.view(email, computer, row)

    def on_again(self, email, computer, *, id, note):
        row = self._move(email, id, "working", "returned")
        row["turn"] += 1
        row.setdefault("sent_back", []).append({"at": "now", "note": note})
        return self.view(email, computer, row)

    def on_close(self, email, computer, *, id, proof):
        row = self._move(email, id, "closed", "returned")
        row["proof"] = proof
        return self.view(email, computer, row)
