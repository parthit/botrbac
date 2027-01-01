"""The routes a computer uses for handoffs of code: `/api/terminal/handoffs/<action>`.

Each is a POST that the computer signed with its own key (feature.py checks that and which
computer it is). Here only the shape of the request is checked: every action takes the fields
it is listed with and no others, so nothing in a request can ask for what only a person may
decide. For a sealed handoff it is fewer fields (`Code.sealed_only`). What a request may do is
decided in handoffs/code.py.
"""

from collections.abc import Callable
from typing import Any

from ..bridge.common import one_line
from ..handoffs.code import Code
from ..handoffs.records import HandoffError
from ..handoffs.service import Agent
from .device import Terminal

# The largest is a sealed piece, or a draft that names a thousand files.
MAX_BODY = 1024 * 1024

STATUS = {
    "invalid_input": 400,
    "permission_denied": 403,
    "person_only": 403,
    "not_found": 404,
    "limit_reached": 429,
    "rate_limited": 429,
    "too_many_requests": 429,
    "limit_unavailable": 503,
}

Said = dict[str, Any]
_CREATE = frozenset(
    {"to", "title", "brief", "kind", "sealed", "to_terminal", "parts", "size", "files", "base"}
    | {"patch_sha256", "limits", "ends_at", "check"}
)
_RETURN = frozenset(
    ["id", "turn", "parts", "size", "summary", "claimed", "tests", "patch_sha256", "run", "upload"]
)
ACTIONS: dict[str, tuple[frozenset[str], Callable[[Code, Agent, Said], Said]]] = {
    "create": (_CREATE, lambda code, me, said: code.create(me, said)),
    "part": (
        frozenset({"id", "turn", "direction", "seq", "data", "upload"}),
        lambda code, me, said: code.put(me, said),
    ),
    "get_part": (
        frozenset({"id", "turn", "direction", "seq"}),
        lambda code, me, said: code.fetch(me, said),
    ),
    "list": (frozenset(), lambda code, me, said: code.all(me)),
    "show": (frozenset({"id", "run"}), lambda code, me, said: code.show(me, said)),
    "accept": (
        frozenset({"id", "turn"}),
        lambda code, me, said: code.accept(me, said.get("id"), said.get("turn")),
    ),
    "decline": (frozenset({"id"}), lambda code, me, said: code.decline(me, said.get("id"))),
    "stop": (frozenset({"id"}), lambda code, me, said: code.stop(me, said.get("id"))),
    "message": (
        frozenset({"id", "kind", "text", "box", "run"}),
        lambda code, me, said: code.message(me, said),
    ),
    "messages": (
        frozenset({"id", "after"}),
        lambda code, me, said: code.messages(me, said.get("id"), said.get("after")),
    ),
    "return": (_RETURN, lambda code, me, said: code.give_back(me, said)),
    "again": (
        frozenset({"id", "turn", "note", "box"}),
        lambda code, me, said: code.again(me, said),
    ),
    "close": (
        frozenset({"id", "proof"}),
        lambda code, me, said: code.close(me, said.get("id"), said.get("proof")),
    ),
    "where": (
        frozenset({"id", "isolated", "checks", "run", "over"}),
        lambda code, me, said: code.where(me, said, said.pop("signed_at", 0)),
    ),
}


def agent(terminal: Terminal) -> Agent:
    return Agent(terminal.email, terminal.id, one_line(terminal.name, 100))


def answer(
    code: Code, terminal: Terminal, action: str, said: Said, signed_at: int = 0
) -> tuple[int, Said]:
    """(status, JSON) for one request of this computer, which signed it at that time."""
    known = ACTIONS.get(action)
    if known is None:
        return 404, {"error": "not_found", "message": "There is no such request."}
    fields, run = known
    if set(said) - fields:
        name = one_line(sorted(set(said) - fields)[0], 40)
        return 400, {"error": "invalid_input", "message": f"{action} does not take {name}."}
    try:
        me = agent(terminal)
        said = code.sealed_only(me, action, said)
        if action == "where":  # the one that has to know which of two is the newer
            said = said | {"signed_at": signed_at}
        return 200, run(code, me, said)
    except HandoffError as exc:
        status = STATUS.get(exc.code, 409)
        return status, {**exc.details, "error": exc.code, "message": exc.message}
