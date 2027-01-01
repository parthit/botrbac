"""`botrbac gateway`: one MCP server in front of the person's other MCP servers.

Agents (Claude Code, Codex, Cursor, Gemini CLI, ...) connect to this over stdio. It
connects to each upstream server listed in config.json, exposes their tools as
`<server>__<tool>`, hides the tools the role does not allow, checks every call before
forwarding it, and writes one audit row per call (identifiers and decisions only). Events
a server offers go the same way (events.py).
"""

import asyncio
import contextlib
import json
import logging
import os
import re
import sys
from collections.abc import AsyncIterator, Mapping
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from mcp import Client, MCPError, types
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
from mcp.server import apply_extensions
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from . import __version__, approvals, envfile, events, handoff, policy, senders, state
from .events import EventType, Inbox
from .patterns import RESERVED_SERVERS, normalize_server, safe_tool
from .protect import refusal
from .queue import AuditQueue
from .sealing import describe, seal

logger = logging.getLogger("botrbac.gateway")
SEPARATOR = "__"
SYNC_EVERY = 60.0


def load_config() -> dict[str, Any]:
    """Raises state.Damaged when config.json is there but cannot be read: "no servers"
    would be wrong, and a command that then saved its own list would lose the rest."""
    state.require_intact("config.json")
    return {"servers": (state.read_json("config.json") or {}).get("servers") or {}}


def servers_to_run() -> dict[str, Any]:
    """The servers in config.json that can be started. Only for running them: one bad entry
    must not stop the others, and the agent's log says which was left out."""
    try:
        return dict(load_config()["servers"])
    except state.Damaged as exc:
        data = state.read_json("config.json")
        servers = data.get("servers") if isinstance(data, dict) else None
        if not isinstance(servers, dict):
            print(f"botrbac: {exc}", file=sys.stderr)
            return {}
    usable = {}
    for name, spec in servers.items():
        why = state.server_problem(name, spec)
        if why:
            print(f"botrbac: {state.Damaged('config.json', why)} It was skipped.", file=sys.stderr)
        else:
            usable[name] = spec
    return usable


@dataclass
class Upstream:
    name: str
    session: Client
    tools: list[types.Tool] = field(default_factory=list)
    events: list[EventType] = field(default_factory=list)
    inbox: Inbox | None = None  # needed to stream events
    origin: str = ""  # which server a cursor belongs to
    sender_fields: tuple[str, ...] = ()


@dataclass
class Route:
    upstream: Upstream
    tool: types.Tool
    tool_id: str


# botrbac's own tools: the person's Vault on the website, for an agent on this computer.
# Checked against the role like any other tool, under these ids.
OWN = "botrbac"
_VAULT_TOOLS = (
    types.Tool(
        name="vault_list",
        description=(
            "List the items in your human's Bot RBAC Vault that this computer may read: "
            "id, name and description. Never a value."
        ),
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
    ),
    types.Tool(
        name="vault_read",
        description=(
            "Read one Vault item's value by id (from vault_list). Give a reason in a few "
            "words: your human sees it, and every read is logged. Use the value only for "
            "the task you were given; do not print it or write it to a file."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "item_id": {"type": "string", "description": "The item's id from vault_list."},
                "reason": {"type": "string", "description": "Why you need it, in a few words."},
            },
            "required": ["item_id", "reason"],
            "additionalProperties": False,
        },
    ),
)

# Asks the person about a call the hook blocked (approvals.py). Not checked against the
# role: it runs nothing, and it is what an agent is told to call when the role says no.
_ASK_TOOL = types.Tool(
    name=approvals.TOOL,
    description=(
        "Ask your human to allow a call that Bot RBAC blocked, when the block gave you a "
        "request_id. They see the exact call and choose: just this time, add it to the role, "
        "or no. If they allow it, make exactly the same call again. If they say no, do not "
        "ask again or work around it."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "request_id": {"type": "string", "description": "The id from the blocked call."}
        },
        "required": ["request_id"],
        "additionalProperties": False,
    },
)
# How long the question stays open in the terminal, and how long the gateway then watches for
# the click on the website, before the agent is told to come back to it.
ANSWER_WAIT = 600.0
CONFIRM_WAIT = 120.0
CONFIRM_EVERY = 5.0


class Asker:
    """The agent's program, as far as it can put a question to the person (MCP elicitation)."""

    def __init__(self, ctx: ServerRequestContext[Any] | None = None):
        self.session: Any = None
        self.request_id: Any = None
        self.form = self.link = False
        client = ctx.session.client_params if ctx is not None else None
        can = client.capabilities.elicitation if client is not None else None
        # An agent that names its protocol in every request (from 2026-07-28) cannot be sent a
        # question while its call runs: it gets the link, and the website tells the person.
        if ctx is None or can is None or not ctx.session.can_send_request:
            return
        self.session, self.request_id = ctx.session, ctx.request_id
        self.link = can.url is not None
        # A client from before the two kinds were told apart says neither: it has forms.
        self.form = can.form is not None or not self.link

    async def choose(self, message: str, choices: list[tuple[str, str]]) -> str:
        """The value chosen, "no" when the person declined, "" when nobody answered."""
        if not self.form:
            return ""
        schema = {
            "type": "object",
            "properties": {
                "answer": {
                    "type": "string",
                    "title": "Allow it?",
                    "oneOf": [{"const": value, "title": title} for value, title in choices],
                }
            },
            "required": ["answer"],
        }
        try:
            async with asyncio.timeout(ANSWER_WAIT):
                result = await self.session.elicit_form(message, schema, self.request_id)
        except Exception as exc:  # noqa: BLE001 - it can still be answered on the website
            print(f"botrbac: could not ask in the terminal: {_reason(exc)}", file=sys.stderr)
            return ""
        if result.action == "decline":
            return "no"
        answer = (result.content or {}).get("answer") if result.action == "accept" else None
        return answer if answer in [value for value, _title in choices] else ""

    async def open(self, message: str, url: str, request_id: str) -> bool:
        """Offer to open the website. False when it cannot, or the person did not want to."""
        if not self.link:
            return False
        try:
            async with asyncio.timeout(ANSWER_WAIT):
                result = await self.session.elicit_url(message, url, request_id, self.request_id)
        except Exception as exc:  # noqa: BLE001 - the agent shows the link instead
            print(f"botrbac: could not offer the website: {_reason(exc)}", file=sys.stderr)
            return False
        return bool(result.action == "accept")


class Gateway:
    def __init__(
        self,
        enforcer: policy.Enforcer,
        queue: AuditQueue,
        agent: str | None = None,
        api: Any = None,
        events_only: bool = False,
    ):
        self.enforcer = enforcer
        self.queue = queue
        self.agent = agent
        self.api = api
        self.events_only = events_only  # `botrbac listen`: no tools for anyone to call
        self.routes: dict[str, Route] = {}
        self.failed: dict[str, str] = {}
        self.events = events.Events(self)
        # Exposed name -> botrbac's own tool. Only with a login to ask the website with.
        self.own: dict[str, types.Tool] = {}
        if api is not None and not events_only:
            for tool in _VAULT_TOOLS:
                self.own[f"{OWN}{SEPARATOR}{tool.name}"] = tool
            state.note_seen(tools=[f"{OWN}/{t.name}" for t in _VAULT_TOOLS])
            state.note_routes(self._offered())

    # ---- upstream servers ------------------------------------------------------

    async def connect(self, stack: AsyncExitStack, servers: dict[str, Any]) -> None:
        for raw_name, spec in servers.items():
            name = normalize_server(str(raw_name))
            if name in RESERVED_SERVERS:
                # `event/...` and the like mean something else in a role.
                name = f"{name}-upstream"
                print(
                    f"botrbac: the name of server {raw_name!r} is reserved; it is used as {name}",
                    file=sys.stderr,
                )
            try:
                upstream = await _start(stack, name, spec)
            except Exception as exc:  # noqa: BLE001 - one broken server must not stop the rest
                self.failed[name] = type(exc).__name__
                print(f"botrbac: could not start {name}: {_reason(exc)}", file=sys.stderr)
                continue
            self.add(upstream)

    def add(self, upstream: Upstream) -> None:
        self.events.add(upstream)
        seen = [etype.id for _upstream, etype in self.events.routes.values()]
        if self.events_only:
            state.note_seen(tools=seen)
            return
        for tool in upstream.tools:
            exposed = f"{upstream.name}{SEPARATOR}{safe_tool(tool.name)}"[:128]
            tool_id = f"{upstream.name}/{safe_tool(tool.name)}"
            if exposed in self.routes or exposed in self.own or exposed == approvals.EXPOSED:
                # Two names that clean up the same ("a b" and "a_b"): keep the first, so
                # a role written for one never quietly applies to the other.
                print(
                    f"botrbac: skipped {upstream.name} tool {tool.name!r}: its name clashes "
                    f"with another tool as {exposed}",
                    file=sys.stderr,
                )
                continue
            self.routes[exposed] = Route(upstream, tool, tool_id)
        state.note_seen(tools=[*(r.tool_id for r in self.routes.values()), *seen])
        state.note_routes(self._offered())

    def _offered(self) -> list[str]:
        asks = [approvals.EXPOSED] if self.api is not None else []
        return [*self.routes, *self.own, *asks]

    # ---- MCP handlers ----------------------------------------------------------

    def visible_tools(self) -> list[types.Tool]:
        out = [
            types.Tool(
                name=exposed,
                description=f"[{OWN}] {tool.description}",
                input_schema=tool.input_schema,
            )
            for exposed, tool in sorted(self.own.items())
            if self.enforcer.decide(f"{OWN}/{tool.name}").allowed
        ]
        if self.api is not None:
            out.append(
                _ASK_TOOL.model_copy(
                    update={
                        "name": approvals.EXPOSED,
                        "description": f"[{OWN}] {_ASK_TOOL.description}",
                    }
                )
            )
        for exposed, route in sorted(self.routes.items()):
            if not self.enforcer.decide(route.tool_id).allowed:
                continue
            tool = route.tool
            schema = senders.shown(tool.input_schema, route.upstream.sender_fields)
            out.append(
                types.Tool(
                    name=exposed,
                    title=tool.title,
                    description=f"[{route.upstream.name}] {tool.description or ''}".strip(),
                    input_schema=schema,
                    output_schema=tool.output_schema,
                    annotations=tool.annotations,
                )
            )
        return out

    async def call(
        self,
        exposed: str,
        arguments: dict[str, Any],
        tool_use_id: str | None = None,
        asker: Asker | None = None,
    ) -> types.CallToolResult:
        # The agent's ids (session, prompt, call, subagent), left by its PreToolUse hook.
        # Provenance only: they never change the decision below.
        ids: dict[str, Any] = await asyncio.to_thread(handoff.take, exposed, arguments, tool_use_id)
        if exposed == approvals.EXPOSED and self.api is not None:
            return await self._ask(arguments, ids, asker or Asker())
        if exposed in self.own:
            return await self._call_own(self.own[exposed], arguments, ids)
        route = self.routes.get(exposed)
        if route is None:
            self._record(
                decision="deny",
                reason="unknown tool",
                tool=f"unknown/{safe_tool(exposed)}",
                agent=self.agent or "mcp-client",
                via="gateway",
                command=describe(arguments),
                **policy.session_fields(),
                **ids,
            )
            return _error(f"Unknown tool {exposed!r}.")
        decision = self.enforcer.decide(route.tool_id)
        row = {
            "tool": route.tool_id,
            "agent": self.agent or "mcp-client",
            "role": decision.role,
            "via": "gateway",
            "command": describe(arguments),
            **policy.session_fields(),
            **ids,
        }
        # Named as an agent names an MCP tool, so it is not read as one of the agent's own.
        named = f"mcp__{route.tool_id.replace('/', '__', 1)}"
        more = envfile.protected_files(self.agent)
        guarded = refusal(named, arguments, None, more) or envfile.refusal(
            self.agent, named, arguments, Path.cwd()
        )
        if guarded:
            self._record(decision="deny", reason="protected file", **row)
            return _error(f"Blocked by Bot RBAC: {route.tool_id}: {guarded}.")
        if not decision.allowed:
            self._record(decision="deny", reason=decision.reason, **row)
            return _error(policy.blocked_text(route.tool_id, decision))
        sent, fields = arguments, route.upstream.sender_fields
        try:
            if fields:
                sent = senders.pin(route.tool.input_schema, arguments, fields, self.agent)
        except senders.SenderError as exc:
            self._record(decision="deny", reason="sender name", **row)
            return _error(f"Blocked by Bot RBAC: {route.tool_id}: {exc}.")
        try:
            result = await route.upstream.session.call_tool(route.tool.name, sent)
        except Exception as exc:  # noqa: BLE001 - report to the agent, keep the gateway up
            self._record(decision="error", reason=type(exc).__name__, **row)
            return _error(f"{route.upstream.name} failed: {type(exc).__name__}")
        self._record(decision="allow", reason="error" if result.is_error else "ok", **row)
        # A server on the new protocol signs each answer with its name. To the agent this
        # answer is the gateway's, and the SDK signs it so when the name is not there.
        if result.meta and types.SERVER_INFO_META_KEY in result.meta:
            del result.meta[types.SERVER_INFO_META_KEY]
            result.meta = result.meta or None
        return result

    def _record(self, **row: Any) -> None:
        """Write the audit row. A failure here (a full disk) is reported on stderr and
        changes nothing: told that a finished call failed, an agent would repeat it."""
        try:
            self.queue.add(**row)
        except Exception as exc:  # noqa: BLE001 - said below, and the call goes on
            print(f"botrbac: could not record this call: {exc}", file=sys.stderr)

    async def _call_own(
        self, tool: types.Tool, arguments: dict[str, Any], ids: dict[str, Any]
    ) -> types.CallToolResult:
        """vault_list and vault_read: the role decides here, the website decides which
        items this computer may read, and the value is in no audit row."""
        tool_id = f"{OWN}/{tool.name}"
        decision = self.enforcer.decide(tool_id)
        agent = self.agent or "mcp-client"
        row = {
            "tool": tool_id,
            "agent": agent,
            "role": decision.role,
            "via": "gateway",
            "command": describe(arguments),
            **policy.session_fields(),
            **ids,
        }
        if not decision.allowed:
            self._record(decision="deny", reason=decision.reason, **row)
            return _error(policy.blocked_text(tool_id, decision))
        try:
            if tool.name == "vault_list":
                body = await asyncio.to_thread(self.api.vault_list, agent)
            else:
                body = await asyncio.to_thread(
                    self.api.vault_read,
                    str(arguments.get("item_id") or ""),
                    str(arguments.get("reason") or ""),
                    agent,
                )
        except Exception as exc:  # noqa: BLE001 - report to the agent, keep the gateway up
            self._record(decision="error", reason=type(exc).__name__, **row)
            return _error(f"The Vault could not be reached: {_vault_trouble(exc)}")
        refused = isinstance(body.get("error"), str)
        self._record(decision="allow", reason="error" if refused else "ok", **row)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(body))],
            structured_content=body,
            is_error=refused,
        )

    # ---- asking the person about a blocked call ----------------------------------

    async def _ask(
        self, arguments: dict[str, Any], ids: dict[str, Any], asker: Asker
    ) -> types.CallToolResult:
        """ask_permission: the question in the terminal, the record on the website. Every
        answer goes through the website, which alone can sign an approval or change a role."""
        request_id = str(arguments.get("request_id") or "")
        row = {
            "tool": f"{OWN}/{approvals.TOOL}",
            "agent": self.agent or "mcp-client",
            "via": "gateway",
            "command": describe(arguments),
            **policy.session_fields(),
            **ids,
        }
        request = await asyncio.to_thread(approvals.get, request_id)
        if request is None:
            self._record(decision="allow", reason="error", **row)
            return _error(
                "There is no open request with this id: it was used, or it is more than a day "
                "old. Make the blocked call again to get a new one."
            )
        if request.get("refused"):
            self._record(decision="allow", reason="ok", **row)
            return _said_no()
        try:
            result = await self._settle(request, asker)
        except Exception as exc:  # noqa: BLE001 - report to the agent, keep the gateway up
            self._record(decision="error", reason=type(exc).__name__, **row)
            return _error(
                f"The person could not be asked: {_ask_trouble(exc)} The call stays blocked."
            )
        self._record(decision="allow", reason="ok", **row)
        return result

    async def _settle(self, request: dict[str, Any], asker: Asker) -> types.CallToolResult:
        site = await asyncio.to_thread(self.api.request_permission, _for_site(request, asker))
        if site.get("status") == "pending" and not site.get("wants_role"):
            message, choices = _question(request, site)
            answer = await asker.choose(message, choices)
            if answer:
                site = await asyncio.to_thread(self.api.answer_permission, request["id"], answer)
        if site.get("status") == "pending" and site.get("wants_role"):
            site = await self._confirmed(request, site, asker)
        return await asyncio.to_thread(self._outcome, request, site)

    async def _confirmed(
        self, request: dict[str, Any], site: dict[str, Any], asker: Asker
    ) -> dict[str, Any]:
        """The person chose "add to role": that takes a click on the website, where only
        they are signed in. Watch for it a while, so the agent can go straight on."""
        opened = await asker.open(
            "Confirm on the Bot RBAC site to add this to the role.",
            str(site.get("url") or ""),
            request["id"],
        )
        if not opened:
            return site
        loop = asyncio.get_running_loop()
        until = loop.time() + CONFIRM_WAIT
        while site.get("status") == "pending" and loop.time() < until:
            await asyncio.sleep(CONFIRM_EVERY)
            site = await asyncio.to_thread(self.api.request_permission, _for_site(request, asker))
        return site

    def _outcome(self, request: dict[str, Any], site: dict[str, Any]) -> types.CallToolResult:
        """Put the website's answer into force here, and tell the agent what to do next."""
        status = site.get("status")
        if status == "once":
            why = approvals.accept(request, site.get("grant"))
            if not why:
                return _text(
                    "Allowed, just this time. Make exactly the same call again within "
                    f"{int(site.get('minutes') or 10)} minutes; it works once."
                )
            approvals.forget(request["id"])
            return _error(
                f"The approval cannot be used here: {why}. Make the blocked call again to get "
                "a new request."
            )
        if status == "role":
            policy.refresh(self.api)
            approvals.forget(request["id"])
            return _text(f"Added to the role {site.get('role_name')!r}. Make the call again.")
        if status == "denied":
            approvals.refuse(request["id"])
            return _said_no()
        if status == "pending":
            confirm = (
                "The person chose to add this to the role, which they confirm on the website"
                if site.get("wants_role")
                else "Nobody has answered yet. The person can answer on the website"
            )
            return _text(
                f"{confirm}. Show them this link: {site.get('url')} The call stays blocked until "
                "then. Once they say it is done, call ask_permission again with the same "
                "request_id."
            )
        approvals.forget(request["id"])
        return _error("The request has expired. Make the blocked call again to get a new one.")

    # ---- background sync -------------------------------------------------------

    async def keep_synced(self) -> None:
        from .sync import sync

        while True:
            if self.api is not None:
                with contextlib.suppress(Exception):  # noqa: BLE001 - the rows wait for the next round
                    await asyncio.to_thread(sync, self.api, self.queue)
            await asyncio.sleep(SYNC_EVERY)

    def server(self) -> Server[Any]:
        """Serves both kinds of agent: one that opens with `initialize` (up to 2025-11-25) and
        one that names its protocol in every request (from 2026-07-28)."""

        async def list_tools(
            ctx: ServerRequestContext[Any], params: types.PaginatedRequestParams | None
        ) -> types.ListToolsResult:
            self._note_agent(ctx)
            return types.ListToolsResult(tools=self.visible_tools())

        async def call_tool(
            ctx: ServerRequestContext[Any], params: types.CallToolRequestParams
        ) -> types.CallToolResult:
            self._note_agent(ctx)
            return await self.call(
                params.name, params.arguments or {}, _tool_use_id(params.meta), Asker(ctx)
            )

        app: Server[Any] = Server(
            OWN, version=__version__, on_list_tools=list_tools, on_call_tool=call_tool
        )
        if self.events.routes:
            apply_extensions(app, [events.EventsExtension(self.events)])
            app.middleware.append(events.without_events)
        return app

    def _note_agent(self, ctx: ServerRequestContext[Any]) -> None:
        client = ctx.session.client_params
        if self.agent or client is None:
            return
        self.agent = re.sub(r"[^A-Za-z0-9_.-]", "-", client.client_info.name)[:40] or None


# Keys under which an MCP client may send the agent's own call id in a request's
# `_meta` (Claude Code uses the first). Used only to pair the hook's ids with the call.
_META_CALL_IDS = ("claudecode/toolUseId", "toolUseId", "tool_use_id")


def _tool_use_id(meta: Mapping[str, Any] | None) -> str | None:
    for key in _META_CALL_IDS:
        found = (meta or {}).get(key)
        if isinstance(found, str):
            return found
    return None


def _vault_trouble(exc: BaseException) -> str:
    code = str(getattr(exc, "code", "") or "")
    if code == "vault_unavailable":
        return "this Bot RBAC site has no Vault."
    if code == "signature_required":
        return "this computer has no signing key yet. Run: botrbac login"
    return code or type(exc).__name__


def _for_site(request: dict[str, Any], asker: Asker) -> dict[str, Any]:
    """What the website is told about a blocked call: the tool, the programs and the digest.
    What the call says goes only with Record commands on, sealed to the website's key."""
    body = {k: request[k] for k in ("id", "tool", "agent", "shell", "programs", "digest")}
    body["terminal"] = asker.form  # else the website notifies the person
    key = policy.command_key()
    if key and request.get("text"):
        body["command"] = seal(key, request["id"], str(request["text"]))
    return body


def _question(request: dict[str, Any], site: dict[str, Any]) -> tuple[str, list[tuple[str, str]]]:
    """The question as the person reads it, and what they can choose."""
    agent = str(request.get("agent") or "An agent")
    shared = [str(name) for name in site.get("others") or []]
    role = str(site.get("role_name") or "")
    used = f" (also used by {', '.join(shared)})" if shared else ""
    what = "run a command" if request.get("shell") else f"use {request['tool']}"
    lines = [
        f"{agent} wants to {what} that the role {role!r}{used} does not allow:",
        "",
        approvals.shown(request),
        "",
        f"In {request.get('folder')}",
    ]
    if request.get("programs"):
        lines.append(f"Programs it runs: {', '.join(request['programs'])}")
    choices = [("once", "Just this time")]
    add = ", ".join(str(p) for p in site.get("add") or [])
    if add:
        to = f"a copy of {role}, for this computer" if site.get("copies") else role
        lines.append(f"Add to role would add: {add}")
        choices.append(("role", f"Add to {to} (confirm on the site)"))
    choices.append(("no", "No"))
    return "\n".join(lines), choices


def _ask_trouble(exc: BaseException) -> str:
    code = str(getattr(exc, "code", "") or "")
    if code == "signature_required":
        return "this computer has no signing key yet. They can run: botrbac login."
    if code == "too_many_requests":
        return "too many requests are waiting. They can answer those first, in the Inbox."
    if code == "paused":
        return "this computer is paused: its role is No tools."
    if code in ("answered", "expired"):
        return "the request was answered or has expired. Call ask_permission again to see."
    if code == "Not Found":
        return "this Bot RBAC site is older than botrbac here and cannot take requests."
    return f"the Bot RBAC site could not be reached ({code or type(exc).__name__})."


def _said_no() -> types.CallToolResult:
    return _error(
        "The person said no. Do not ask again or look for a way around it; carry on without "
        "this call, or tell them what you cannot do."
    )


def _text(message: str) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=message)])


def _error(message: str) -> types.CallToolResult:
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=message)], is_error=True
    )


async def _all_tools(session: Client) -> list[types.Tool]:
    tools: list[types.Tool] = []
    cursor = None
    for _ in range(50):
        page = await session.list_tools(cursor=cursor)
        tools.extend(page.tools)
        cursor = page.next_cursor
        if not cursor:
            break
    return tools


@contextlib.asynccontextmanager
async def _web(url: str, headers: dict[str, str]) -> AsyncIterator[Any]:
    async with (
        create_mcp_http_client(headers=headers) as http,
        streamable_http_client(url, http_client=http) as streams,
    ):
        yield streams


def _client(
    spec: dict[str, Any], mode: Literal["auto", "legacy"], inbox: Inbox | None = None
) -> Client:
    inbox = inbox or Inbox()
    if spec.get("url"):
        transport: Any = _web(str(spec["url"]), dict(spec.get("headers") or {}))
    else:
        params = StdioServerParameters(
            command=str(spec["command"]),
            args=[str(a) for a in spec.get("args") or []],
            env={**os.environ, **{str(k): str(v) for k, v in (spec.get("env") or {}).items()}},
            cwd=spec.get("cwd"),
        )
        transport = stdio_client(params, errlog=sys.stderr)
    # No cache: the tools are listed once, here, and a list must come from the server itself.
    return Client(inbox.watch(transport), mode=mode, cache=None, middleware=[inbox.filter])


@contextlib.asynccontextmanager
async def _open(spec: dict[str, Any], inbox: Inbox) -> AsyncIterator[Client]:
    """A connection to one upstream: {command, args, env} or {url, headers}.

    It asks for the newest protocol first (`server/discover`) and goes back to `initialize`
    when the server does not know that. A program that stops at a request it does not know is
    started once more and opened the old way."""
    async with AsyncExitStack() as stack:
        try:
            client = await stack.enter_async_context(_client(spec, "auto", inbox))
        except (MCPError, ExceptionGroup):  # the closed connection, alone or in a group
            if spec.get("url"):
                raise
            client = await stack.enter_async_context(_client(spec, "legacy", inbox))
        yield client


def _reason(exc: BaseException) -> str:
    """One line for a failure, looking inside the group a transport's tasks raise."""
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    return str(exc) or type(exc).__name__


async def _start(stack: AsyncExitStack, name: str, spec: dict[str, Any]) -> Upstream:
    """Open one upstream in a task of its own and wait until it has listed its tools.

    A transport runs background tasks, and one that fails (a web server that cannot be
    reached) cancels whatever task opened it. Opened in the gateway's own task, that took
    every other server down with it. In its own task, only that upstream is lost. The
    task stays until the gateway closes, so the transport is closed where it was opened.
    """
    loop = asyncio.get_running_loop()
    ready: asyncio.Future[Upstream] = loop.create_future()
    done = asyncio.Event()

    async def run() -> None:
        try:
            inbox = Inbox()
            async with _open(spec, inbox) as session:
                upstream = Upstream(
                    name,
                    session,
                    await _all_tools(session),
                    await events.types_of(name, session, web=bool(spec.get("url"))),
                    inbox,
                    events.origin(name, spec),
                    tuple(spec.get("sender_fields") or ()),
                )
                if not ready.done():
                    ready.set_result(upstream)
                await done.wait()
        except BaseException as exc:  # noqa: BLE001 - reported below, never raised into the gateway
            if not ready.done():
                # Cancelled by its own transport's failure, or failed outright.
                ready.set_exception(RuntimeError(_reason(exc)))
            elif not done.is_set() and not isinstance(exc, asyncio.CancelledError):
                print(f"botrbac: lost {name}: {_reason(exc)}", file=sys.stderr)
            if isinstance(exc, asyncio.CancelledError):
                raise  # cancelled stays cancelled: `close` below, or the loop shutting down

    task = asyncio.create_task(run(), name=f"botrbac-upstream-{name}")

    async def close() -> None:
        done.set()
        with contextlib.suppress(BaseException):  # noqa: BLE001 - closing: nothing left to tell
            await asyncio.wait_for(task, 5)
        if ready.done() and not ready.cancelled():
            ready.exception()  # read, so one nobody waited for is not reported at exit

    stack.push_async_callback(close)
    return await ready


@contextlib.asynccontextmanager
async def running(gateway: Gateway, servers: dict[str, Any]) -> AsyncIterator[None]:
    """`gateway` with its servers started and its role and rows kept in step with the
    website. What is still queued is sent on the way out."""
    api = gateway.api
    if api is not None and gateway.enforcer.stale():
        await asyncio.to_thread(policy.refresh, api)
    async with AsyncExitStack() as stack:
        await gateway.connect(stack, servers)
        syncer = asyncio.create_task(gateway.keep_synced())
        try:
            yield
        finally:
            syncer.cancel()
            if api is not None:
                from .sync import sync

                with contextlib.suppress(Exception):  # noqa: BLE001 - the rows wait for the next sync
                    await asyncio.to_thread(sync, api, gateway.queue)


async def serve(agent: str | None, api: Any) -> None:
    gateway = Gateway(policy.Enforcer(), AuditQueue(), agent, api)
    # Without any server the agent still has the Vault tools.
    async with running(gateway, servers_to_run()):
        app = gateway.server()
        async with stdio_server() as (read, write):
            await app.run(read, write, app.create_initialization_options())
