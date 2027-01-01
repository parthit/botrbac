"""What `/mcp` puts on the wire for a client up to 2025-11-25 stays what it was on mcp 1.30.

tests/fixtures/mcp_wire.json was recorded there (tests/wire_record.py says how). The
differences mcp 2 brings are written out below, each with its reason. Another one is a
change that every connected assistant sees: fix it, or add it here with the reason.
"""

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from tests.wire_record import OLD_VERSIONS, frame, prepared, short, steady

BEFORE = json.loads((Path(__file__).parent / "fixtures" / "mcp_wire.json").read_text())


def _error(code: int, message: str, ident: Any = 7, **data: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": ident, "error": {"code": code, "message": message, **data}}


_NOT_ONE_MESSAGE = "Body must be a single JSON-RPC message"

# Name -> the new body. The status and headers stay, unless `STATUS` names the entry.
BODIES: dict[str, Any] = {
    # The codes the protocol gives these. They were 0, which means nothing.
    "rpc resources/read": _error(-32602, "Unknown resource: file:///x", data={"uri": "file:///x"}),
    "rpc prompts/get": _error(-32602, "Unknown prompt: nothing"),
    # The code for a method nobody has, with the method's name.
    "rpc no/such/method": _error(-32601, "Method not found", data="no/such/method"),
    "rpc logging/setLevel": _error(-32601, "Method not found", data="logging/setLevel"),
    "rpc completion/complete": _error(-32601, "Method not found", data="completion/complete"),
    # A body that is not a message is no longer quoted back with pydantic's reasons.
    "no id, no method": _error(-32600, _NOT_ONE_MESSAGE, None),
    "a batch": _error(-32600, _NOT_ONE_MESSAGE, None),
    "not JSON-RPC": _error(-32600, _NOT_ONE_MESSAGE),
    "not JSON": _error(-32700, "Parse error", None),
    # `Accept: */*` accepts JSON. It was refused.
    "accept anything": {"jsonrpc": "2.0", "id": 7, "result": {}},
    # A version that is not an old one is read as a new one, which says more in the body.
    "an unknown version": _error(
        -32602,
        "params._meta must be an object carrying the required "
        "'io.modelcontextprotocol/protocolVersion' and "
        "'io.modelcontextprotocol/clientCapabilities' envelope keys",
    ),
}
STATUS = {"accept anything": 200}
# An answer to nobody in particular has the id null, as JSON-RPC says, and not "server-error".
NO_ID = ("accept events only", "accept a page", "no accept")


def _expected() -> dict[str, Any]:
    now = copy.deepcopy(BEFORE)
    for version in (*OLD_VERSIONS, "1999-01-01"):
        # An empty list of experiments is left out.
        capabilities = now[f"initialize {version}"]["body"]["result"]["capabilities"]
        assert capabilities.pop("experimental") == {}
        # MCP Events are offered. A client that does not know them leaves this alone.
        assert "extensions" not in capabilities
        # So are pages for apps that can show them, to those that say so (apps.py).
        capabilities["extensions"] = {
            "io.modelcontextprotocol/events": {"listChanged": False},
            "io.modelcontextprotocol/ui": {},
        }
    for name, body in BODIES.items():
        assert now[name]["body"] != body, f"{name} is as it was: take it out of BODIES"
        now[name]["body"] = body
        now[name]["status"] = STATUS.get(name, now[name]["status"])
    for name in NO_ID:
        assert now[name]["body"]["id"] == "server-error"
        now[name]["body"]["id"] = None
    return now


@pytest.fixture(scope="module")
def said() -> dict[str, Any]:
    wire, _ = prepared()
    return short(frame(wire, wire.world.token))


def test_the_same_messages_are_sent(said) -> None:
    assert list(said) == list(BEFORE)


@pytest.mark.parametrize("name", list(BEFORE))
def test_an_answer_is_what_it_was(said, name) -> None:
    assert said[name] == _expected()[name]


@pytest.mark.parametrize("made", ["FBZihvJunusswijkcVNcwA", "bGOsjJAjZXASzCOdvsUzVQ"])
def test_an_id_with_no_digit_in_it_is_masked_too(made) -> None:
    assert steady(f'"{made}"') == '"<secret>"'
    assert steady('"structuredContent"') == '"structuredContent"'
