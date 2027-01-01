"""An MCP server that only knows `initialize` (the 2025-11-25 protocol and before), written
without the SDK so that it stays one. Over stdio, or over HTTP with a port as the second
argument. The first argument is what it does with a request it does not know yet:

- `says`: answers "Method not found", as most servers do.
- `strict`: refuses everything before `initialize`, as mcp 1.x does.
- `stops`: the program ends.
- `silent`: no answer.

Its tool list comes in two pages. `whoami` says which protocol version it was opened with."""

import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

MODE = sys.argv[1] if len(sys.argv) > 1 else "says"
SCHEMA = {"type": "object", "properties": {"number": {"type": "integer"}}}
opened: dict[str, str] = {}


def _tool(name: str) -> dict[str, Any]:
    return {"name": name, "description": name, "inputSchema": SCHEMA}


def answer(message: dict[str, Any]) -> dict[str, Any] | None:
    method, params = message.get("method"), message.get("params") or {}
    if "id" not in message:
        return None

    def ok(result: Any) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": message["id"], "result": result}

    def no(code: int, why: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": message["id"], "error": {"code": code, "message": why}}

    if method == "initialize":
        opened["version"] = params["protocolVersion"]
        return ok(
            {
                "protocolVersion": opened["version"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "old", "version": "1"},
            }
        )
    if not opened:
        if MODE == "stops":
            sys.exit(3)
        if MODE == "silent":
            return None
        if MODE == "strict":
            return no(-32602, "Invalid request parameters")
    if method == "tools/list":
        if params.get("cursor") == "2":
            return ok({"tools": [_tool("get_issue")]})
        return ok({"tools": [_tool("whoami"), _tool("break_it")], "nextCursor": "2"})
    if method == "tools/call":
        text = opened["version"] if params["name"] == "whoami" else json.dumps(params["arguments"])
        return ok(
            {
                "content": [{"type": "text", "text": text}],
                "structuredContent": {"said": text},
                "isError": params["name"] == "break_it",
            }
        )
    return no(-32601, "Method not found")


class Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.headers.get("X-Key") != "k":
            self._send(401, None)
            return
        said = answer(message)
        self._send(202 if said is None else 200, said)

    def do_GET(self) -> None:
        self._send(405, None)

    do_DELETE = do_GET

    def _send(self, status: int, body: Any) -> None:
        raw = b"" if body is None else json.dumps(body).encode()
        self.send_response(status)
        if body is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *_: Any) -> None:
        pass


if __name__ == "__main__":
    if len(sys.argv) > 2:
        httpd = HTTPServer(("127.0.0.1", int(sys.argv[2])), Handler)
        print(httpd.server_port, flush=True)
        httpd.serve_forever()
    for line in sys.stdin:
        said = answer(json.loads(line))
        if said is not None:
            print(json.dumps(said), flush=True)
